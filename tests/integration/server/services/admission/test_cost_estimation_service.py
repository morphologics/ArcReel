"""Tests for CostEstimationService."""

import json
from pathlib import Path

import pytest
from sqlalchemy import update

from arcreel_market_core.video_backend_contract import VideoGenerationRequest, VideoGenerationResult
from lib.backends.providers import PROVIDER_GEMINI, CallStatus
from lib.backends.video_backends.ark import Seedance2VideoBackend
from lib.catalog import query as catalog
from lib.config.resolver import ConfigResolver
from lib.db.models.api_call import ApiCall
from lib.db.repositories.usage_repo import SettlementInput, UsageRepository
from lib.generation.video_request_facts import (
    VideoRequestCostFacts,
    VideoRequestFacts,
    VideoRequestFactsFailure,
)
from lib.script.reference_video.request_projection import (
    configured_reference_request_facts,
    project_reference_unit_request,
)
from lib.video_runtime.builtin import builtin_video_metered_usage
from lib.video_runtime.resolution import read_video_request_facts
from server.services.admission import cost_estimation
from server.services.admission.cost_estimation import CostEstimationService, quote_video_request
from tests.catalog_support import install_catalog, with_entry_changes
from tests.factories import activate_reference_project, make_video_request_facts
from tests.fakes import fake_reference_request_facts


async def _seed_call(
    db_factory,
    project_name: str,
    call_type: str,
    model: str,
    *,
    provider: str = PROVIDER_GEMINI,
    resolution: str | None = None,
    segment_id: str | None = None,
    output_path: str | None = None,
    usage_tokens: int | None = None,
    cost_amount: float | None = None,
    currency: str | None = None,
    unpriced: bool = False,
    status: CallStatus = CallStatus.SUCCESS,
) -> None:
    """Write one completed call record directly via UsageRepository (equivalent to the old UsageTracker seeding).

    When ``cost_amount`` is non-null it bypasses automatic price-table computation and settles to that value; used
    by tests that do not depend on specific provider pricing and care only about split/aggregation logic (e.g. unit
    cost spread back to shots). Seed rows carry no reported usage; without ``cost_amount`` they are recorded as
    unpriced per the settlement rules.
    """
    async with db_factory() as session:
        repo = UsageRepository(session)
        cid = await repo.start_call(
            project_name=project_name,
            call_type=call_type,
            model=model,
            provider=provider,
            resolution=resolution,
            segment_id=segment_id,
        )
        await repo.finish_call(
            cid,
            status=status,
            settlement=SettlementInput(usage_tokens=usage_tokens, cost_amount=cost_amount, currency=currency),
            output_path=output_path,
        )
        if unpriced:
            # # Settlement only writes numbers as cost; unpriced (NULL) rows change the column directly, equivalent to settling a
            # # built-in provider with no unit price found.
            await session.execute(
                update(ApiCall).where(ApiCall.id == cid).values(cost_amount=None, unpriced_reason="missing_rate")
            )
            await session.commit()


def _make_script(
    episode: int,
    segment_ids: list[str],
    durations: list[int],
    generated_assets_overrides: list[dict] | None = None,
) -> dict:
    """Helper to create a narration episode script dict."""
    default_assets = {"storyboard_image": None, "video_clip": None, "status": "pending"}
    segments = []
    for i, (sid, dur) in enumerate(zip(segment_ids, durations, strict=True)):
        assets = {**default_assets}
        if generated_assets_overrides and i < len(generated_assets_overrides):
            assets.update(generated_assets_overrides[i])
        segments.append(
            {
                "segment_id": sid,
                "episode": episode,
                "duration_seconds": dur,
                "segment_break": False,
                "novel_text": "text",
                "characters_in_segment": [],
                "scenes": [],
                "props": [],
                "image_prompt": {
                    "scene": "s",
                    "composition": {"shot_type": "medium", "lighting": "l", "ambiance": "a"},
                },
                "video_prompt": {"action": "a", "camera_motion": "Static", "ambiance_audio": "aa"},
                "generated_assets": assets,
            }
        )
    return {
        "episode": episode,
        "title": f"Episode {episode}",
        "content_mode": "narration",
        "duration_seconds": sum(durations),
        "summary": "test",
        "novel": {"title": "t", "chapter": "c"},
        "segments": segments,
    }


def _make_ad_script(shot_ids: list[str], durations: list[int]) -> dict:
    """Helper to create an ad episode script dict (flat shots[])."""
    shots = []
    for sid, dur in zip(shot_ids, durations, strict=True):
        shots.append(
            {
                "shot_id": sid,
                "section": "hook",
                "duration_seconds": dur,
                "voiceover_text": "口播文案" * 10,
                "products_in_shot": [],
                "image_prompt": {
                    "scene": "s",
                    "composition": {"shot_type": "medium", "lighting": "l", "ambiance": "a"},
                },
                "video_prompt": {"action": "a", "camera_motion": "Static", "ambiance_audio": "aa"},
                "generated_assets": {"storyboard_image": None, "video_clip": None, "status": "pending"},
            }
        )
    return {
        "episode": 1,
        "title": "Ad",
        "content_mode": "ad",
        "duration_seconds": sum(durations),
        "novel": {"title": "t", "chapter": "c"},
        "shots": shots,
    }


def _make_reference_video_script(episode: int, content_mode: str, unit_specs: list[tuple[str, int]]) -> dict:
    """Helper to create a reference_video episode script dict (video_units[])."""
    units = []
    for unit_id, duration in unit_specs:
        units.append(
            {
                "unit_id": unit_id,
                "text": "t",
                "duration_seconds": duration,
                "generated_assets": {"video_clip": None, "status": "pending"},
            }
        )
    return {
        "episode": episode,
        "title": f"Episode {episode}",
        "content_mode": content_mode,
        "generation_mode": "reference_video",
        "duration_seconds": sum(d for _, d in unit_specs),
        "novel": {"title": "t", "chapter": "c"},
        "video_units": units,
    }


@pytest.fixture(autouse=True)
def active_video_pricing_models(monkeypatch):
    """费用用例验证请求与计量，关停行为由生命周期用例验证。"""
    data = catalog.factory_snapshot()
    for model in ("veo-3.1-generate-preview", "veo-3.1-fast-generate-preview", "veo-3.1-lite-generate-preview"):
        data = with_entry_changes(data, "gemini-aistudio", model, discontinued=False, shutdown_date=None)
    install_catalog(monkeypatch, data)


class TestCostEstimationService:
    async def test_storyboard_facts_failure_reports_each_segment_without_video_quote(
        self, db_factory, set_video_request_facts
    ):
        failure = VideoRequestFactsFailure(
            "video_supported_durations_incompatible",
            (("provider", "gemini-aistudio"), ("model", "veo-3.1-generate-preview"), ("resolution", "1080p")),
        )
        set_video_request_facts(failure)
        project = {
            "content_mode": "narration",
            "generation_mode": "storyboard",
            "video_provider_i2v": "gemini-aistudio/veo-3.1-generate-preview",
            "episodes": [{"episode": 1, "title": "Ep1", "script_file": "ep1.json"}],
        }
        result = await CostEstimationService(ConfigResolver(db_factory), db_factory).compute(
            project, {"ep1.json": _make_script(1, ["E1S001", "E1S002"], [8, 8])}, project_name="failed-facts"
        )
        for segment in result["episodes"][0]["segments"]:
            assert segment["estimate"]["video"] == {}
            assert segment["request_projection"]["allowed"] is False
            problem = segment["request_projection"]["problems"][0]
            assert (problem["code"], problem["action"], problem["params"]) == (
                failure.code,
                failure.action,
                failure.parameters(),
            )

    @pytest.mark.parametrize("generation_mode", ["storyboard", "reference_video"])
    @pytest.mark.parametrize("explicit_resolution", [False, True])
    @pytest.mark.parametrize(
        ("provider", "model", "selected_resolution", "duration"),
        [
            ("gemini-aistudio", "veo-3.1-generate-preview", "1080p", 8),
            ("grok", "grok-imagine-video-1.5", "1080p", 8),
            ("dashscope", "wan3.0-video", "1080p", 8),
            ("grok", "grok-imagine-video", "720p", 8),
            ("minimax", "MiniMax-H3", "2k", 6),
            ("minimax", "MiniMax-Hailuo-2.3", "1080p", 6),
            ("kling", "kling-v3", "4k", 8),
            ("vidu", "viduq3-turbo", "1080p", 8),
            # # Video tokens are estimated with the official formula; when the provider reports tokens equal to the formula, amounts match.
            ("ark", "doubao-seedance-2-0-260128", "1080p", 8),
        ],
    )
    async def test_video_estimate_uses_request_resolution_and_settlement_pricing(
        self,
        db_factory,
        generation_mode,
        explicit_resolution,
        provider,
        model,
        selected_resolution,
        duration,
    ):
        resolution = selected_resolution if explicit_resolution else None
        project = {
            "title": "Test",
            "content_mode": "narration",
            "generation_mode": generation_mode,
            "video_provider_i2v": f"{provider}/{model}",
            "episodes": [{"episode": 1, "title": "Ep1", "script_file": "ep1.json"}],
        }
        if resolution is not None:
            project["model_settings"] = {f"{provider}/{model}": {"resolution": resolution}}
        script = (
            _make_script(1, ["E1S001"], [duration])
            if generation_mode == "storyboard"
            else _make_reference_video_script(1, "narration", [("E1U1", duration)])
        )

        result = await CostEstimationService(ConfigResolver(db_factory), db_factory).compute(
            project, {"ep1.json": script}, project_name="test-pricing-source"
        )

        estimate = result["episodes"][0]["segments"][0]["estimate"]["video"]
        assert estimate
        assert all(amount > 0 for amount in estimate.values())

        executed = await read_video_request_facts(
            project,
            route=generation_mode,
            generation_type="i2v",
            resolver=ConfigResolver(db_factory),
        )
        assert isinstance(executed, VideoRequestFacts)
        request = VideoGenerationRequest(
            prompt="p",
            output_path=Path("out.mp4"),
            aspect_ratio="9:16",
            duration_seconds=duration,
            resolution=executed.resolution,
            start_image=Path("storyboard.png") if generation_mode == "storyboard" else None,
            generate_audio=executed.requested_generate_audio,
        )
        tokens = (
            Seedance2VideoBackend.estimate_video_tokens(resolution=executed.resolution, ratio="9:16", seconds=duration)
            if provider == "ark"
            else None
        )
        result_reported = VideoGenerationResult(
            video_path=Path("out.mp4"),
            provider=provider,
            model=model,
            duration_seconds=duration,
            usage_tokens=int(tokens) if tokens is not None else None,
        )
        reported = builtin_video_metered_usage(provider, model, request, result_reported)
        async with db_factory() as session:
            usage = UsageRepository(session)
            call_id = await usage.start_call(
                project_name="test-pricing-source",
                call_type="video",
                provider=provider,
                model=model,
                resolution=executed.resolution,
                duration_seconds=duration,
                generate_audio=executed.generate_audio,
                segment_id="billed",
            )
            await usage.finish_call(
                call_id,
                status="success",
                settlement=SettlementInput(usage_tokens=result_reported.usage_tokens, usage=(reported,)),
            )
            actual = await usage.get_actual_costs_by_segment("test-pricing-source")
        assert estimate == actual["billed"]["video"]

    async def test_reference_bucket_quotes_match_execution_facts_and_settlement(self, db_factory):
        i2v = "gemini-aistudio/veo-3.1-generate-preview"
        r2v = "gemini-aistudio/veo-3.1-fast-generate-preview"
        project = {
            "content_mode": "narration",
            "generation_mode": "reference_video",
            "video_provider_i2v": i2v,
            "video_provider_r2v": r2v,
            "model_settings": {i2v: {"resolution": "720p"}, r2v: {"resolution": "1080p"}},
            "characters": {"A": {"name": "A"}},
            "episodes": [{"episode": 1, "script_file": "ep1.json"}],
        }
        script = _make_reference_video_script(1, "narration", [("i2v", 8), ("r2v", 8)])
        script["video_units"][1]["text"] = "@[A] 走进房间"
        resolver = ConfigResolver(db_factory)
        result = await CostEstimationService(resolver, db_factory).compute(
            project, {"ep1.json": script}, project_name="bucket-resolutions"
        )
        segments = {segment["segment_id"]: segment for segment in result["episodes"][0]["segments"]}
        for bucket, resolution, allowed in (("i2v", "720p", (4, 6, 8)), ("r2v", "1080p", (8,))):
            executed = await read_video_request_facts(
                project,
                route="reference_video",
                generation_type=bucket,
                resolver=resolver,
            )
            assert isinstance(executed, VideoRequestFacts)
            assert executed.resolution == resolution
            assert executed.allowed_durations == allowed
            assert segments[bucket]["request_projection"]["capability"] == bucket
            async with db_factory() as session:
                usage = UsageRepository(session)
                call_id = await usage.start_call(
                    project_name="bucket-resolutions",
                    call_type="video",
                    provider=executed.provider_id,
                    model=executed.model_id,
                    resolution=executed.resolution,
                    duration_seconds=8,
                    generate_audio=executed.generate_audio,
                    segment_id=bucket,
                )
                reported = builtin_video_metered_usage(
                    executed.provider_id,
                    executed.model_id,
                    VideoGenerationRequest(
                        prompt="p",
                        output_path=Path("out.mp4"),
                        aspect_ratio="9:16",
                        duration_seconds=8,
                        resolution=executed.resolution,
                        reference_images=[Path("characters/A.png")] if bucket == "r2v" else None,
                        generate_audio=executed.requested_generate_audio,
                    ),
                    VideoGenerationResult(
                        video_path=Path("out.mp4"),
                        provider=executed.provider_id,
                        model=executed.model_id,
                        duration_seconds=8,
                    ),
                )
                await usage.finish_call(call_id, status="success", settlement=SettlementInput(usage=(reported,)))
                actual = await usage.get_actual_costs_by_segment("bucket-resolutions")
            assert segments[bucket]["estimate"]["video"], segments[bucket]["request_projection"]
            assert segments[bucket]["estimate"]["video"] == actual[bucket]["video"]

    async def test_reference_estimate_buckets_an_unclaimed_sheet_like_admission_and_execution(
        self, db_factory, tmp_path: Path, set_video_request_facts
    ):
        """Quote uses the same criteria as admission and execution: a unit with the image on disk but unclaimed by the
        artifact manifest falls to i2v and is not quoted due to the split; claimed units are quoted as r2v.
        """
        set_video_request_facts(
            {
                "i2v": make_video_request_facts(
                    route="reference_video", generation_type="i2v", model_id="veo-3.1-generate-preview"
                ),
                "r2v": make_video_request_facts(
                    route="reference_video",
                    generation_type="r2v",
                    model_id="veo-3.1-fast-generate-preview",
                    supported_durations=(8,),
                    allowed_durations=(8,),
                ),
            }
        )
        (tmp_path / "characters").mkdir()
        (tmp_path / "characters" / "张三.png").write_bytes(b"image")
        project = activate_reference_project(
            tmp_path, {"characters": {"张三": {"description": "x", "character_sheet": "characters/张三.png"}}}
        )
        project["characters"]["李四"] = {"description": "y", "character_sheet": "characters/李四.png"}
        (tmp_path / "characters" / "李四.png").write_bytes(b"image")
        (tmp_path / "project.json").write_text(json.dumps(project, ensure_ascii=False), encoding="utf-8")
        script = _make_reference_video_script(1, "narration", [("E1U1", 8), ("E1U2", 8)])
        script["video_units"][0]["text"] = "@[张三] 推门"
        script["video_units"][1]["text"] = "@[李四] 回头"
        resolver = ConfigResolver(db_factory)

        result = await CostEstimationService(resolver, db_factory, project_path=tmp_path).compute(
            project, {"scripts/episode_1.json": script}, project_name="unclaimed-sheet"
        )
        lookup = configured_reference_request_facts(project, resolver)
        projections = {
            unit["unit_id"]: await project_reference_unit_request(
                project=project, script=script, unit=unit, project_path=tmp_path, request_facts_lookup=lookup
            )
            for unit in script["video_units"]
        }

        segments = {segment["segment_id"]: segment for segment in result["episodes"][0]["segments"]}
        claimed, unclaimed = segments["E1U1"]["request_projection"], segments["E1U2"]["request_projection"]
        assert claimed["capability"] == projections["E1U1"].hydrated_generation_type == "r2v"
        assert unclaimed["capability"] == projections["E1U2"].hydrated_generation_type == "i2v"
        assert (
            [problem["code"] for problem in unclaimed["problems"]]
            == [problem.code for problem in projections["E1U2"].blocking_problems]
            == ["reference_asset_missing", "reference_capability_changed"]
        )
        assert segments["E1U2"]["estimate"]["video"] == {}
        assert projections["E1U1"].cost is not None
        quote = await quote_video_request(projections["E1U1"].cost, db_factory)
        assert quote is not None
        assert quote.amount is not None
        assert quote.amount > 0
        assert segments["E1U1"]["estimate"]["video"] == {quote.currency: quote.amount}

    async def test_shared_video_quote_exposes_exact_amount_currency_and_request_coordinates(self, db_factory):
        quote = await quote_video_request(
            VideoRequestCostFacts(
                request_facts=make_video_request_facts(
                    provider_id="grok", model_id="grok-imagine-video", resolution="720p", generate_audio=True
                ),
                duration_seconds=8,
                aspect_ratio="16:9",
            ),
            db_factory,
        )

        assert quote is not None
        assert quote.to_payload() == {
            "amount": pytest.approx(0.56),
            "currency": "USD",
            "provider_id": "grok",
            "model_id": "grok-imagine-video",
            "request_duration_seconds": 8,
            "unpriced_reason": None,
        }

    @pytest.mark.parametrize(
        ("has_audio_track", "controllable", "requested", "expected"),
        [
            (True, False, False, False),
            # Switch controllable (Vertex, including user-added models with a relaxed audio track): follows the switch
            (True, True, False, False),
            (False, False, True, True),
            (True, True, True, True),
        ],
    )
    def test_provider_request_audio_is_what_execution_sends(self, has_audio_track, controllable, requested, expected):
        """The request reconstructed by the estimate carries the audio switch actually sent at execution; the call
        channel meters by the switch in the request.
        """
        facts = make_video_request_facts(
            provider_id="gemini-vertex",
            requested_generate_audio=requested,
            has_audio_track=has_audio_track,
            audio_switch_controllable=controllable,
        )

        request = VideoRequestCostFacts(facts, 8, aspect_ratio="16:9").provider_request()

        assert request.generate_audio is expected

    async def test_ark_video_tokens_are_estimated_by_the_official_formula(self, db_factory):
        """Seedance 2.0 estimates video tokens as (input video seconds + output seconds) x width x height x 24 / 1024,
        then prices by the price table.
        """
        quote = await quote_video_request(
            VideoRequestCostFacts(
                request_facts=make_video_request_facts(
                    provider_id="ark", model_id="doubao-seedance-2-0-260128", resolution="720p"
                ),
                duration_seconds=5,
                aspect_ratio="16:9",
                has_first_frame=True,
            ),
            db_factory,
        )

        assert quote is not None
        # # 5 x 1280 x 720 x 24 / 1024 = 108000 tokens, 720p without input video 46 CNY / million tokens
        assert (quote.amount, quote.currency, quote.unpriced_reason) == (pytest.approx(4.968), "CNY", None)

    async def test_video_tokens_without_an_estimate_are_unpriced_not_guessed(self, db_factory):
        """When aspect ratio is left to upstream adaptation the pixel count is unknown and video tokens have no estimate:
        this estimate is recorded as unpriced, not guessed by a fixed tokens-per-second.
        """
        quote = await quote_video_request(
            VideoRequestCostFacts(
                request_facts=make_video_request_facts(
                    provider_id="ark", model_id="doubao-seedance-2-0-260128", resolution="720p"
                ),
                duration_seconds=5,
                aspect_ratio="adaptive",
            ),
            db_factory,
        )

        assert quote is not None
        assert (quote.amount, quote.currency, quote.unpriced_reason) == (None, None, "no_usage_estimate")

    async def test_estimate_single_episode(self, db_factory):
        resolver = ConfigResolver(db_factory)
        service = CostEstimationService(resolver, db_factory)

        project_data = {
            "title": "Test",
            "content_mode": "narration",
            "episodes": [{"episode": 1, "title": "Ep1", "script_file": "ep1.json"}],
        }
        scripts = {"ep1.json": _make_script(1, ["E1S001", "E1S002"], [6, 8])}

        result = await service.compute(project_data, scripts, project_name="test")

        assert len(result["episodes"]) == 1
        ep = result["episodes"][0]
        assert len(ep["segments"]) == 2
        for seg in ep["segments"]:
            assert "image" in seg["estimate"]
            assert "video" in seg["estimate"]
            for cost in seg["estimate"].values():
                assert isinstance(cost, dict)
                assert all(isinstance(v, (int, float)) for v in cost.values())

    @pytest.mark.parametrize("segment_id", [None, "E1S001"])
    async def test_settled_failed_text_counts_towards_project_spend(self, db_factory, segment_id):
        await _seed_call(
            db_factory,
            "qa-cost",
            "text",
            "model",
            segment_id=segment_id,
            cost_amount=0.046635,
            currency="USD",
            status=CallStatus.FAILED,
        )

        service = CostEstimationService(ConfigResolver(db_factory), db_factory)
        result = await service.compute({"episodes": []}, {}, project_name="qa-cost")

        assert result["project_totals"] == {"estimate": {}, "actual": {"text": {"USD": 0.046635}}}

    async def test_actual_costs_included(self, db_factory):
        resolver = ConfigResolver(db_factory)
        service = CostEstimationService(resolver, db_factory)

        await _seed_call(
            db_factory,
            "proj",
            "image",
            "gemini-3.1-flash-image",
            resolution="1K",
            cost_amount=0.067,
            currency="USD",
            segment_id="E1S001",
            output_path="a.png",
        )

        project_data = {
            "title": "Test",
            "content_mode": "narration",
            "episodes": [{"episode": 1, "title": "Ep1", "script_file": "ep1.json"}],
        }
        scripts = {"ep1.json": _make_script(1, ["E1S001"], [6])}

        result = await service.compute(project_data, scripts, project_name="proj")

        seg = result["episodes"][0]["segments"][0]
        assert seg["actual"]["image"]["USD"] == pytest.approx(0.067)
        assert "unassigned" not in result["episodes"][0]["totals"]["actual"]
        assert "unassigned" not in result["project_totals"]["actual"]

    async def test_duplicate_unit_id_does_not_double_count_actual_cost(self, db_factory):
        resolver = ConfigResolver(db_factory)
        service = CostEstimationService(resolver, db_factory)
        await _seed_call(
            db_factory,
            "duplicate-unit",
            "video",
            "veo-3.1",
            provider="veo",
            segment_id="E1U1",
            cost_amount=1.25,
            currency="USD",
        )
        project_data = {
            "title": "Test",
            "content_mode": "narration",
            "generation_mode": "reference_video",
            "episodes": [{"episode": 1, "title": "Ep1", "script_file": "ep1.json"}],
        }
        scripts = {
            "ep1.json": _make_reference_video_script(
                1,
                "narration",
                [("E1U1", 5), ("E1U1", 5)],
            )
        }

        result = await service.compute(project_data, scripts, project_name="duplicate-unit")

        assert result["episodes"][0]["totals"]["actual"]["video"]["USD"] == pytest.approx(1.25)
        assert result["project_totals"]["actual"]["video"]["USD"] == pytest.approx(1.25)

    async def test_deleted_unit_actual_cost_is_reconciled_as_unassigned(self, db_factory):
        resolver = ConfigResolver(db_factory)
        service = CostEstimationService(resolver, db_factory)
        await _seed_call(
            db_factory,
            "deleted-unit",
            "video",
            "veo-3.1",
            provider="veo",
            segment_id="E1U1",
            cost_amount=1.25,
            currency="USD",
        )
        project_data = {
            "title": "Test",
            "content_mode": "narration",
            "generation_mode": "reference_video",
            "episodes": [{"episode": 1, "title": "Ep1", "script_file": "ep1.json"}],
        }
        scripts = {"ep1.json": _make_reference_video_script(1, "narration", [("E1U2", 5)])}

        result = await service.compute(project_data, scripts, project_name="deleted-unit")

        episode = result["episodes"][0]
        assert episode["totals"]["actual"]["unassigned"]["USD"] == pytest.approx(1.25)
        assert result["project_totals"]["actual"]["unassigned"]["USD"] == pytest.approx(1.25)

    async def test_replaced_script_reconciles_all_historical_actual_costs(self, db_factory):
        resolver = ConfigResolver(db_factory)
        service = CostEstimationService(resolver, db_factory)
        for unit_id, amount, call_type in (
            ("E1U1", 0.4, "image"),
            ("E1U2", 1.6, "video"),
            ("E1U3", 0.2, "audio"),
        ):
            await _seed_call(
                db_factory,
                "replaced-script",
                call_type,
                "historical-model",
                segment_id=unit_id,
                cost_amount=amount,
                currency="USD",
            )
        project_data = {
            "title": "Test",
            "content_mode": "narration",
            "generation_mode": "reference_video",
            "episodes": [{"episode": 1, "title": "Ep1", "script_file": "ep1.json"}],
        }
        scripts = {"ep1.json": _make_reference_video_script(1, "narration", [("E1U9", 5)])}

        result = await service.compute(project_data, scripts, project_name="replaced-script")

        episode = result["episodes"][0]
        assert episode["totals"]["actual"]["unassigned"]["USD"] == pytest.approx(2.2)
        assert result["project_totals"]["actual"]["unassigned"]["USD"] == pytest.approx(2.2)

    async def test_missing_script_episode_still_gets_history_row(self, db_factory):
        """An episode whose script file is missing is not estimated, but its historical spend must still land on its row."""
        resolver = ConfigResolver(db_factory)
        service = CostEstimationService(resolver, db_factory)
        await _seed_call(
            db_factory,
            "missing-script",
            "video",
            "historical-model",
            segment_id="E2U1",
            cost_amount=1.5,
            currency="USD",
        )
        project_data = {
            "title": "Test",
            "content_mode": "narration",
            "generation_mode": "reference_video",
            "episodes": [
                {"episode": 1, "title": "Ep1", "script_file": "ep1.json"},
                {"episode": 2, "title": "Ep2", "script_file": "ep2.json"},
            ],
        }
        # # ep2.json is not in scripts: simulate the script file lost while episode metadata remains in project.json
        scripts = {"ep1.json": _make_reference_video_script(1, "narration", [("E1U1", 5)])}

        result = await service.compute(project_data, scripts, project_name="missing-script")

        episodes = result["episodes"]
        assert [ep["episode"] for ep in episodes] == [1, 2]
        assert episodes[1]["title"] == "Ep2"
        assert episodes[1]["segments"] == []
        assert episodes[1]["totals"]["actual"]["unassigned"]["USD"] == pytest.approx(1.5)
        assert result["project_totals"]["actual"]["unassigned"]["USD"] == pytest.approx(1.5)

    async def test_null_segment_history_counts_as_unassigned(self, db_factory):
        """Historical video/audio with empty segment_id and unclassifiable images are also real spend."""
        resolver = ConfigResolver(db_factory)
        service = CostEstimationService(resolver, db_factory)
        await _seed_call(
            db_factory,
            "null-segment",
            "video",
            "historical-model",
            segment_id=None,
            cost_amount=2.0,
            currency="USD",
        )
        await _seed_call(
            db_factory,
            "null-segment",
            "audio",
            "historical-model",
            segment_id=None,
            cost_amount=0.5,
            currency="USD",
        )
        await _seed_call(
            db_factory,
            "null-segment",
            "image",
            "historical-model",
            segment_id=None,
            output_path="misc/legacy.png",
            cost_amount=0.3,
            currency="USD",
        )
        await _seed_call(
            db_factory,
            "null-segment",
            "image",
            "historical-model",
            segment_id=None,
            output_path="characters/hero.png",
            cost_amount=0.7,
            currency="USD",
        )
        project_data = {
            "title": "Test",
            "content_mode": "narration",
            "generation_mode": "reference_video",
            "episodes": [{"episode": 1, "title": "Ep1", "script_file": "ep1.json"}],
        }
        scripts = {"ep1.json": _make_reference_video_script(1, "narration", [("E1U1", 5)])}

        result = await service.compute(project_data, scripts, project_name="null-segment")

        project_actual = result["project_totals"]["actual"]
        # # Asset sheets listed by type; the rest (other images + video + audio) go to unassigned
        assert project_actual["characters"]["USD"] == pytest.approx(0.7)
        assert project_actual["unassigned"]["USD"] == pytest.approx(2.8)
        assert "unassigned" not in result["episodes"][0]["totals"]["actual"]

    async def test_unit_id_named_like_project_sentinel_is_not_double_counted(self, db_factory):
        """When a script uses the sentinel key literal as unit_id, its spend is counted once (the sentinel key does not
        share values with real IDs).
        """
        resolver = ConfigResolver(db_factory)
        service = CostEstimationService(resolver, db_factory)
        await _seed_call(
            db_factory,
            "sentinel-unit",
            "video",
            "historical-model",
            segment_id="__project__",
            cost_amount=3.0,
            currency="USD",
        )
        project_data = {
            "title": "Test",
            "content_mode": "narration",
            "generation_mode": "reference_video",
            "episodes": [{"episode": 1, "title": "Ep1", "script_file": "ep1.json"}],
        }
        scripts = {"ep1.json": _make_reference_video_script(1, "narration", [("__project__", 5)])}

        result = await service.compute(project_data, scripts, project_name="sentinel-unit")

        project_actual = result["project_totals"]["actual"]
        assert project_actual["video"]["USD"] == pytest.approx(3.0)
        assert "unassigned" not in project_actual

    async def test_grid_actual_costs_apportioned_to_scenes(self, db_factory):
        """Grid actual cost should be split evenly among scenes sharing the grid_id."""
        resolver = ConfigResolver(db_factory)
        service = CostEstimationService(resolver, db_factory)

        grid_id = "grid_abc123"
        seg_ids = [f"E1S{i:03d}" for i in range(1, 10)]  # 9 scenes

        # Record grid image API call
        await _seed_call(
            db_factory,
            "proj",
            "image",
            "gemini-3.1-flash-image",
            resolution="2K",
            cost_amount=0.101,
            currency="USD",
            segment_id=grid_id,
            output_path="g.png",
        )

        # All 9 scenes reference the same grid_id
        overrides = [{"grid_id": grid_id, "grid_cell_index": i} for i in range(9)]
        project_data = {
            "title": "Test",
            "content_mode": "narration",
            "generation_mode": "storyboard",
            "grid_storyboard": True,
            "episodes": [{"episode": 1, "title": "Ep1", "script_file": "ep1.json"}],
        }
        scripts = {"ep1.json": _make_script(1, seg_ids, [6] * 9, generated_assets_overrides=overrides)}

        result = await service.compute(project_data, scripts, project_name="proj")

        # Each scene should get 1/9 of the grid cost
        expected_per_scene = round(0.101 / 9, 6)
        for seg in result["episodes"][0]["segments"]:
            assert seg["actual"]["image"]["USD"] == pytest.approx(expected_per_scene, abs=1e-5)

        # Episode total should equal the full grid cost
        ep_total_image = result["episodes"][0]["totals"]["actual"].get("image", {})
        assert ep_total_image.get("USD", 0) == pytest.approx(0.101, abs=1e-4)

        # Project totals should NOT have a separate "grid" bucket
        assert "grid" not in result["project_totals"]["actual"]
        # But should have the cost under "image"
        assert result["project_totals"]["actual"]["image"]["USD"] == pytest.approx(0.101, abs=1e-4)

    async def test_grid_duplicate_ids_each_claim_own_share(self, db_factory):
        """One grid covers two entries sharing the same ID (a supported state explicitly accepted by ADR 0053):

        each entry should get its own split share, not count the grid's actual cost twice in the total.
        """
        resolver = ConfigResolver(db_factory)
        service = CostEstimationService(resolver, db_factory)

        grid_id = "grid_dup"
        await _seed_call(
            db_factory,
            "proj-dup",
            "image",
            "historical-model",
            segment_id=grid_id,
            cost_amount=1.0,
            currency="USD",
        )

        overrides = [
            {"grid_id": grid_id, "grid_cell_index": 0},
            {"grid_id": grid_id, "grid_cell_index": 1},
        ]
        project_data = {
            "title": "Test",
            "content_mode": "narration",
            "generation_mode": "storyboard",
            "grid_storyboard": True,
            "episodes": [{"episode": 1, "title": "Ep1", "script_file": "ep1.json"}],
        }
        scripts = {"ep1.json": _make_script(1, ["E1S001", "E1S001"], [6, 6], generated_assets_overrides=overrides)}

        result = await service.compute(project_data, scripts, project_name="proj-dup")

        segments = result["episodes"][0]["segments"]
        assert len(segments) == 2
        for seg in segments:
            assert seg["segment_id"] == "E1S001"
            assert seg["actual"]["image"]["USD"] == pytest.approx(0.5)

        ep_total_image = result["episodes"][0]["totals"]["actual"].get("image", {})
        assert ep_total_image.get("USD", 0) == pytest.approx(1.0)
        assert result["project_totals"]["actual"]["image"]["USD"] == pytest.approx(1.0)

    async def test_grid_duplicate_ids_across_multiple_grids(self, db_factory):
        """The same ID appears 3 times in one grid and also in another grid: each entry gets only the share of its own grid."""
        resolver = ConfigResolver(db_factory)
        service = CostEstimationService(resolver, db_factory)

        for grid_id, amount in (("grid_a", 0.9), ("grid_b", 1.0)):
            await _seed_call(
                db_factory,
                "proj-multi",
                "image",
                "historical-model",
                segment_id=grid_id,
                cost_amount=amount,
                currency="USD",
            )

        overrides = [
            {"grid_id": "grid_a", "grid_cell_index": 0},
            {"grid_id": "grid_a", "grid_cell_index": 1},
            {"grid_id": "grid_a", "grid_cell_index": 2},
            {"grid_id": "grid_b", "grid_cell_index": 0},
            {"grid_id": "grid_b", "grid_cell_index": 1},
        ]
        project_data = {
            "title": "Test",
            "content_mode": "narration",
            "generation_mode": "storyboard",
            "grid_storyboard": True,
            "episodes": [{"episode": 1, "title": "Ep1", "script_file": "ep1.json"}],
        }
        seg_ids = ["E1S001", "E1S001", "E1S001", "E1S001", "E1S002"]
        scripts = {"ep1.json": _make_script(1, seg_ids, [6] * 5, generated_assets_overrides=overrides)}

        result = await service.compute(project_data, scripts, project_name="proj-multi")

        per_scene_costs = [seg["actual"]["image"]["USD"] for seg in result["episodes"][0]["segments"]]
        assert per_scene_costs == pytest.approx([0.3, 0.3, 0.3, 0.5, 0.5])
        assert result["project_totals"]["actual"]["image"]["USD"] == pytest.approx(1.9)

    async def test_grid_actual_split_remainder_sums_exactly(self, db_factory):
        """After splitting a grid's indivisible actual cost (USD 0.101 over 9 shares), the shares must sum exactly to the
        frozen actual cost.
        """
        resolver = ConfigResolver(db_factory)
        service = CostEstimationService(resolver, db_factory)

        grid_id = "grid_remainder"
        seg_ids = [f"E1S{i:03d}" for i in range(1, 10)]  # 9 scenes

        await _seed_call(
            db_factory,
            "proj-rem",
            "image",
            "historical-model",
            segment_id=grid_id,
            cost_amount=0.101,
            currency="USD",
        )

        overrides = [{"grid_id": grid_id, "grid_cell_index": i} for i in range(9)]
        project_data = {
            "title": "Test",
            "content_mode": "narration",
            "generation_mode": "storyboard",
            "grid_storyboard": True,
            "episodes": [{"episode": 1, "title": "Ep1", "script_file": "ep1.json"}],
        }
        scripts = {"ep1.json": _make_script(1, seg_ids, [6] * 9, generated_assets_overrides=overrides)}

        result = await service.compute(project_data, scripts, project_name="proj-rem")

        per_scene_costs = [seg["actual"]["image"]["USD"] for seg in result["episodes"][0]["segments"]]
        assert sum(per_scene_costs) == pytest.approx(0.101, abs=1e-9)

    async def test_claimed_key_keeps_unconsumed_cost_types_as_unassigned(self, db_factory):
        """Claims are per (accounting key, type): the grid key consumes only image; video on the same key must still be
        counted as unassigned.
        """
        resolver = ConfigResolver(db_factory)
        service = CostEstimationService(resolver, db_factory)

        grid_id = "grid_mixed"
        seg_ids = ["E1S001", "E1S002"]
        await _seed_call(
            db_factory,
            "mixed-key",
            "image",
            "historical-model",
            segment_id=grid_id,
            cost_amount=0.6,
            currency="USD",
        )
        await _seed_call(
            db_factory,
            "mixed-key",
            "video",
            "historical-model",
            segment_id=grid_id,
            cost_amount=1.4,
            currency="USD",
        )

        overrides = [{"grid_id": grid_id, "grid_cell_index": i} for i in range(2)]
        project_data = {
            "title": "Test",
            "content_mode": "narration",
            "generation_mode": "storyboard",
            "grid_storyboard": True,
            "episodes": [{"episode": 1, "title": "Ep1", "script_file": "ep1.json"}],
        }
        scripts = {"ep1.json": _make_script(1, seg_ids, [6, 6], generated_assets_overrides=overrides)}

        result = await service.compute(project_data, scripts, project_name="mixed-key")

        project_actual = result["project_totals"]["actual"]
        assert project_actual["image"]["USD"] == pytest.approx(0.6)
        assert project_actual["unassigned"]["USD"] == pytest.approx(1.4)

    async def test_grid_partial_generation_some_without_grid_id(self, db_factory):
        """Scenes without grid_id should have empty actual image cost."""
        resolver = ConfigResolver(db_factory)
        service = CostEstimationService(resolver, db_factory)

        grid_id = "grid_partial"
        seg_ids = [f"E1S{i:03d}" for i in range(1, 6)]  # 5 scenes

        await _seed_call(
            db_factory,
            "proj",
            "image",
            "gemini-3.1-flash-image",
            resolution="2K",
            cost_amount=0.101,
            currency="USD",
            segment_id=grid_id,
            output_path="g.png",
        )

        # Only first 3 scenes have grid_id
        overrides = [
            {"grid_id": grid_id, "grid_cell_index": 0},
            {"grid_id": grid_id, "grid_cell_index": 1},
            {"grid_id": grid_id, "grid_cell_index": 2},
            {},  # no grid_id
            {},  # no grid_id
        ]
        project_data = {
            "title": "Test",
            "content_mode": "narration",
            "generation_mode": "storyboard",
            "grid_storyboard": True,
            "episodes": [{"episode": 1, "title": "Ep1", "script_file": "ep1.json"}],
        }
        scripts = {"ep1.json": _make_script(1, seg_ids, [6] * 5, generated_assets_overrides=overrides)}

        result = await service.compute(project_data, scripts, project_name="proj")

        segments = result["episodes"][0]["segments"]
        expected = round(0.101 / 3, 6)
        for seg in segments[:3]:
            assert seg["actual"]["image"]["USD"] == pytest.approx(expected, abs=1e-5)
        for seg in segments[3:]:
            assert seg["actual"]["image"] == {}

    async def test_single_mode_unaffected_by_grid_logic(self, db_factory):
        """Single generation mode should be completely unaffected by grid apportionment."""
        resolver = ConfigResolver(db_factory)
        service = CostEstimationService(resolver, db_factory)

        await _seed_call(
            db_factory,
            "proj",
            "image",
            "gemini-3.1-flash-image",
            resolution="1K",
            cost_amount=0.067,
            currency="USD",
            segment_id="E1S001",
            output_path="a.png",
        )

        project_data = {
            "title": "Test",
            "content_mode": "narration",
            "generation_mode": "single",
            "episodes": [{"episode": 1, "title": "Ep1", "script_file": "ep1.json"}],
        }
        scripts = {"ep1.json": _make_script(1, ["E1S001", "E1S002"], [6, 8])}

        result = await service.compute(project_data, scripts, project_name="proj")

        seg1 = result["episodes"][0]["segments"][0]
        assert seg1["actual"]["image"]["USD"] == pytest.approx(0.067)
        seg2 = result["episodes"][0]["segments"][1]
        assert seg2["actual"]["image"] == {}

    async def test_grid_estimate_count_follows_4k_gate(self, db_factory, monkeypatch):
        """The estimated grid count follows the same ladder as the 4K gate: a group of 12 scenes fits one 4x4 under 4K,
        but without 4K is capped at 3x3 and needs two, doubling the estimated total.

        Use an entry priced per image (independent of resolution) to separate count changes from unit price changes by
        tier.
        """
        from lib.db.repositories.custom_provider_repo import CustomProviderRepository
        from server.services.admission import cost_estimation as ce

        async with db_factory() as session:
            await CustomProviderRepository(session).create_provider(
                display_name="Custom",
                discovery_format="openai",
                base_url="https://api.example.com",
                api_key="k",
                models=[
                    {
                        "model_id": "img",
                        "display_name": "Img",
                        "endpoint": "openai-images",
                        "entry_binding": "xai/grok-imagine-image",
                    },
                ],
            )
            await session.commit()

        seg_ids = [f"E1S{i:03d}" for i in range(1, 13)]
        project_data = {
            "title": "Test",
            "content_mode": "narration",
            "generation_mode": "storyboard",
            "grid_storyboard": True,
            "image_provider_t2i": "custom-1/img",
            "episodes": [{"episode": 1, "title": "Ep1", "script_file": "ep1.json"}],
        }
        scripts = {"ep1.json": _make_script(1, seg_ids, [6] * 12)}

        async def _estimated_image_total(resolution: str | None) -> float:
            async def _resolution(_r, _project):
                return resolution

            monkeypatch.setattr(ce, "resolve_image_resolution", _resolution)
            service = CostEstimationService(ConfigResolver(db_factory), db_factory)
            result = await service.compute(project_data, scripts, project_name="proj")
            return sum(seg["estimate"]["image"]["USD"] for seg in result["episodes"][0]["segments"])

        total_4k = await _estimated_image_total("4K")
        assert total_4k > 0
        assert await _estimated_image_total("2K") == pytest.approx(total_4k * 2, abs=2e-5)
        assert await _estimated_image_total(None) == pytest.approx(total_4k * 2, abs=2e-5)

    async def test_grid_estimate_prices_at_resolved_resolution(self, db_factory, monkeypatch):
        """Grid images are priced at the resolution tier effective at execution: 4K projects at the 4K price,
        unconfigured falls back to the floor tier.

        9 scenes always split into one grid_9 at any tier; the count is unchanged and the difference comes only from
        unit price.
        """
        from lib.script.grid.layout import GRID_FALLBACK_RESOLUTION
        from server.services.admission import cost_estimation as ce

        seg_ids = [f"E1S{i:03d}" for i in range(1, 10)]
        project_data = {
            "title": "Test",
            "content_mode": "narration",
            "generation_mode": "storyboard",
            "grid_storyboard": True,
            # # Explicitly pin a model with resolution-tiered pricing: the test verifies 'price tier follows the resolution
            # # result' and should not rely on the global default image model happening to be tiered
            "image_provider_t2i": "gemini-aistudio/gemini-3.1-flash-image",
            "episodes": [{"episode": 1, "title": "Ep1", "script_file": "ep1.json"}],
        }
        scripts = {"ep1.json": _make_script(1, seg_ids, [6] * 9)}

        async def _estimated_image_total(resolution: str | None) -> float:
            async def _resolution(_r, _project):
                return resolution

            monkeypatch.setattr(ce, "resolve_image_resolution", _resolution)
            service = CostEstimationService(ConfigResolver(db_factory), db_factory)
            result = await service.compute(project_data, scripts, project_name="proj")
            return sum(seg["estimate"]["image"]["USD"] for seg in result["episodes"][0]["segments"])

        total_2k = await _estimated_image_total("2K")
        total_4k = await _estimated_image_total("4K")
        assert total_2k > 0
        # # This model's 4K price is higher than 2K; the estimate must rise accordingly rather than always using 2K
        assert total_4k > total_2k
        # # With no resolution configured, price at the floor tier, the same source as the tier sent at execution
        assert await _estimated_image_total(None) == pytest.approx(
            await _estimated_image_total(GRID_FALLBACK_RESOLUTION)
        )

    async def test_grid_estimate_without_fallback_tier_in_catalog_is_priced(self, db_factory, monkeypatch):
        """For models whose catalog lacks the floor tier (viduq1 declares only 1080p), with no resolution configured the
        grid sends no tier and is priced at the price table's default tier.
        """
        from server.services.admission import cost_estimation as ce

        async def _unset(_r, _project):
            return None

        monkeypatch.setattr(ce, "resolve_image_resolution", _unset)
        project_data = {
            "title": "Test",
            "content_mode": "narration",
            "generation_mode": "storyboard",
            "grid_storyboard": True,
            "image_provider_t2i": "vidu/viduq1",
            "episodes": [{"episode": 1, "title": "Ep1", "script_file": "ep1.json"}],
        }
        scripts = {"ep1.json": _make_script(1, [f"E1S{i:03d}" for i in range(1, 10)], [6] * 9)}

        service = CostEstimationService(ConfigResolver(db_factory), db_factory)
        result = await service.compute(project_data, scripts, project_name="proj")

        segments = result["episodes"][0]["segments"]
        assert sum(seg["estimate"]["image"].get("CNY", 0) for seg in segments) == pytest.approx(0.625, rel=1e-4)

    async def test_plain_storyboard_estimate_prices_at_resolved_resolution(self, db_factory, monkeypatch):
        """Plain (non-grid) storyboard images are also priced at the resolution tier effective at execution; when
        unconfigured no resolution is sent and the price table's default tier applies.
        """
        from server.services.admission import cost_estimation as ce

        seg_ids = [f"E1S{i:03d}" for i in range(1, 4)]
        project_data = {
            "title": "Test",
            "content_mode": "narration",
            "generation_mode": "storyboard",
            # # Only a model with resolution-tiered pricing makes tier differences observable
            "image_provider_t2i": "gemini-aistudio/gemini-3.1-flash-image",
            "episodes": [{"episode": 1, "title": "Ep1", "script_file": "ep1.json"}],
        }
        scripts = {"ep1.json": _make_script(1, seg_ids, [6] * 3)}

        async def _estimated_image_total(resolution: str | None) -> float:
            async def _resolution(_r, _project):
                return resolution

            monkeypatch.setattr(ce, "resolve_image_resolution", _resolution)
            service = CostEstimationService(ConfigResolver(db_factory), db_factory)
            result = await service.compute(project_data, scripts, project_name="proj")
            return sum(seg["estimate"]["image"]["USD"] for seg in result["episodes"][0]["segments"])

        total_1k = await _estimated_image_total("1K")
        assert total_1k > 0
        # # This model's 4K price is higher than 1K; the estimate must rise accordingly
        assert await _estimated_image_total("4K") > total_1k
        # # Resolution not configured: not sent at execution; the price table's default tier is 1K
        assert await _estimated_image_total(None) == pytest.approx(total_1k)

    async def test_grid_estimate_duplicate_ids_across_groups_each_correct(self, db_factory):
        """Same-ID entries in different groups each show their own group's split estimate and are not overwritten by the
        group written later.
        """
        resolver = ConfigResolver(db_factory)
        service = CostEstimationService(resolver, db_factory)

        # # The first 9 form one group (grid_9, each 1/9 image); the 10th has segment_break and starts another group (grid_4,
        # # a whole image to itself)
        seg_ids = [f"E1S{i:03d}" for i in range(1, 9)] + ["DUP", "DUP"]
        script = _make_script(1, seg_ids, [6] * 10)
        script["segments"][9]["segment_break"] = True

        project_data = {
            "title": "Test",
            "content_mode": "narration",
            "generation_mode": "storyboard",
            "grid_storyboard": True,
            "image_provider_t2i": "gemini-aistudio/gemini-3.1-flash-image",
            "episodes": [{"episode": 1, "title": "Ep1", "script_file": "ep1.json"}],
        }

        result = await service.compute(project_data, {"ep1.json": script}, project_name="proj")
        segments = result["episodes"][0]["segments"]

        unit = segments[9]["estimate"]["image"]["USD"]
        assert unit > 0
        # # Including the 9th, which shares its name with the 10th: keyed by ID it would be overwritten by the later second group
        # # with the full unit price
        for seg in segments[:9]:
            assert seg["estimate"]["image"]["USD"] == pytest.approx(round(unit / 9, 6))

    async def test_project_level_actual_split_by_asset_type(self, db_factory):
        """Project-level image cost should be split into characters/scenes/props by output_path prefix."""
        resolver = ConfigResolver(db_factory)
        service = CostEstimationService(resolver, db_factory)

        # # 3 project-level image calls, landing in characters / scenes / props respectively
        for sub in ("characters", "scenes", "props"):
            await _seed_call(
                db_factory,
                "proj",
                "image",
                "gemini-3.1-flash-image",
                resolution="1K",
                cost_amount=0.067,
                currency="USD",
                output_path=f"projects/proj/{sub}/a.png",
            )

        result = await service.compute(
            {"title": "T", "content_mode": "narration", "episodes": []},
            {},
            project_name="proj",
        )
        actual = result["project_totals"]["actual"]

        assert "characters" in actual
        assert actual["characters"].get("USD", 0) > 0
        assert "scenes" in actual
        assert actual["scenes"].get("USD", 0) > 0
        assert "props" in actual
        assert actual["props"].get("USD", 0) > 0
        # # The old key should not appear
        assert "character_and_clue" not in actual

    async def test_dirty_script_skipped_with_warning(self, db_factory, caplog):
        """One dirty episode script (segments=null) should not make the whole project's cost estimate 5xx; the dirty
        episode degrades to 0 segments + warning, and other normal episodes still take part.
        """
        import logging

        resolver = ConfigResolver(db_factory)
        service = CostEstimationService(resolver, db_factory)

        project_data = {
            "title": "Test",
            "content_mode": "narration",
            "episodes": [
                {"episode": 1, "title": "Ep1", "script_file": "ep1.json"},
                {"episode": 2, "title": "Ep2-dirty", "script_file": "ep2.json"},
                {"episode": 3, "title": "Ep3", "script_file": "ep3.json"},
            ],
        }
        # # ep2 segments is null (dirty data) -> get_storyboard_items raises ScriptEditError
        dirty_script = {
            "episode": 2,
            "title": "Dirty",
            "content_mode": "narration",
            "summary": "t",
            "novel": {"title": "t", "chapter": "c"},
            "segments": None,
        }
        scripts = {
            "ep1.json": _make_script(1, ["E1S001"], [6]),
            "ep2.json": dirty_script,
            "ep3.json": _make_script(3, ["E3S001"], [8]),
        }

        with caplog.at_level(logging.WARNING, logger="server.services.admission.cost_estimation"):
            result = await service.compute(project_data, scripts, project_name="test")

        # # Normal episodes ep1 / ep3 both take part in the estimate; dirty episode ep2 still appears but with empty segments
        assert len(result["episodes"]) == 3
        eps_by_episode = {ep["episode"]: ep for ep in result["episodes"]}
        assert len(eps_by_episode[1]["segments"]) == 1
        assert len(eps_by_episode[2]["segments"]) == 0
        assert len(eps_by_episode[3]["segments"]) == 1

        # # The warning explicitly names which episode was skipped
        warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert any("ep2.json" in m for m in warnings), warnings

    async def test_audio_estimate_per_segment_by_characters(self, db_factory):
        """Narration audio estimate and settlement use the same calculator: novel_text characters are counted per the
        entry's 'Chinese character counts as 2'; models include an audio entry.
        """
        resolver = ConfigResolver(db_factory)
        service = CostEstimationService(resolver, db_factory)

        project_data = {
            "title": "Test",
            "content_mode": "narration",
            "narration_delivery": "use_tts",
            "audio_backend": "dashscope/qwen3-tts-flash",
            "narration_voice": "Cherry",
            "episodes": [{"episode": 1, "title": "Ep1", "script_file": "ep1.json"}],
        }
        script = _make_script(1, ["E1S001", "E1S002"], [6, 8])
        script["segments"][0]["novel_text"] = "字" * 100
        script["segments"][1]["novel_text"] = ""
        scripts = {"ep1.json": script}

        result = await service.compute(project_data, scripts, project_name="test")

        assert result["models"]["audio"] == {"provider": "dashscope", "model": "qwen3-tts-flash"}
        segments = result["episodes"][0]["segments"]
        # # qwen3-tts-flash at CNY 0.8 per 10k characters, Chinese characters count as 2: 100 Chinese characters count as
        # # 200 characters -> 0.016 CNY
        assert segments[0]["estimate"]["audio"]["CNY"] == pytest.approx(0.016)
        # # Segments without source text produce no narration estimate
        assert segments[1]["estimate"]["audio"] == {}
        # # Episode/project totals include audio
        assert result["episodes"][0]["totals"]["estimate"]["audio"]["CNY"] == pytest.approx(0.016)
        assert result["project_totals"]["estimate"]["audio"]["CNY"] == pytest.approx(0.016)

    async def test_post_production_project_has_no_audio_estimate(self, db_factory):
        """Post-production voiceover projects produce no narration audio estimate even if they keep a TTS snapshot; the
        global default does not apply either.
        """
        from lib.config.service import ConfigService

        async with db_factory() as session:
            await ConfigService(session).set_setting("default_audio_backend", "dashscope/qwen3-tts-flash")
            await session.commit()

        service = CostEstimationService(ConfigResolver(db_factory), db_factory)
        project_data = {
            "title": "Test",
            "content_mode": "narration",
            "narration_delivery": "post_production",
            "audio_backend": "dashscope/qwen3-tts-flash",
            "narration_voice": "Cherry",
            "episodes": [{"episode": 1, "title": "Ep1", "script_file": "ep1.json"}],
        }
        script = _make_script(1, ["E1S001"], [6])
        script["segments"][0]["novel_text"] = "字" * 100

        result = await service.compute(project_data, {"ep1.json": script}, project_name="test")

        assert result["episodes"][0]["segments"][0]["estimate"]["audio"] == {}

    async def test_audio_actual_costs_included(self, db_factory):
        """Actual narration cost is aggregated per segment into actual.audio."""
        resolver = ConfigResolver(db_factory)
        service = CostEstimationService(resolver, db_factory)

        await _seed_call(
            db_factory,
            "proj",
            "audio",
            "qwen3-tts-flash",
            provider="dashscope",
            segment_id="E1S001",
            output_path="a.wav",
            usage_tokens=100,
            cost_amount=0.008,
            currency="CNY",
        )

        project_data = {
            "title": "Test",
            "content_mode": "narration",
            "episodes": [{"episode": 1, "title": "Ep1", "script_file": "ep1.json"}],
        }
        scripts = {"ep1.json": _make_script(1, ["E1S001"], [6])}

        result = await service.compute(project_data, scripts, project_name="proj")

        seg = result["episodes"][0]["segments"][0]
        assert seg["actual"]["audio"]["CNY"] == pytest.approx(0.008)
        assert result["project_totals"]["actual"]["audio"]["CNY"] == pytest.approx(0.008)

    async def test_ad_storyboard_estimates_per_shot(self, db_factory):
        """ad project (storyboard-to-video path): returns storyboard image + video estimates per shot, aggregated into
        episode and project totals.
        """
        resolver = ConfigResolver(db_factory)
        service = CostEstimationService(resolver, db_factory)

        project_data = {
            "title": "Ad",
            "content_mode": "ad",
            "generation_mode": "storyboard",
            "image_provider_t2i": "gemini-aistudio/gemini-3.1-flash-image",
            "video_provider_i2v": "gemini-aistudio/veo-3.1-generate-preview",
            "target_duration": 30,
            "episodes": [{"episode": 1, "title": "", "script_file": "ep1.json"}],
        }
        scripts = {"ep1.json": _make_ad_script(["E1S1", "E1S2"], [4, 6])}

        result = await service.compute(project_data, scripts, project_name="ad-proj")

        segments = result["episodes"][0]["segments"]
        assert [seg["segment_id"] for seg in segments] == ["E1S1", "E1S2"]
        for seg in segments:
            assert seg["estimate"]["image"], seg
            assert seg["estimate"]["video"], seg
        # # Video estimate varies with shot duration (per-shot estimate, not an even split of the episode)
        assert segments[0]["estimate"]["video"] != segments[1]["estimate"]["video"]
        assert result["episodes"][0]["totals"]["estimate"]["image"]
        assert result["project_totals"]["estimate"]["video"]

    async def test_ad_voiceover_does_not_produce_audio_estimate(self, db_factory):
        """ad shot voiceover copy produces no narration audio estimate (in this phase, voiced in JianYing after draft export)."""
        from lib.config.service import ConfigService

        async with db_factory() as session:
            await ConfigService(session).set_setting("default_audio_backend", "dashscope/qwen3-tts-flash")
            await session.commit()

        resolver = ConfigResolver(db_factory)
        service = CostEstimationService(resolver, db_factory)

        project_data = {
            "title": "Ad",
            "content_mode": "ad",
            "episodes": [{"episode": 1, "title": "", "script_file": "ep1.json"}],
        }
        scripts = {"ep1.json": _make_ad_script(["E1S1"], [4])}

        result = await service.compute(project_data, scripts, project_name="ad-proj")

        assert result["episodes"][0]["segments"][0]["estimate"]["audio"] == {}

    async def test_ad_reference_video_estimates_self_contained_units(self, db_factory):
        """Ad/short reference-to-video is billed per video_units, skipping storyboard image and standalone audio estimates."""
        resolver = ConfigResolver(db_factory)
        service = CostEstimationService(resolver, db_factory)

        project_data = {
            "title": "Ad",
            "content_mode": "ad",
            "generation_mode": "reference_video",
            "video_provider_i2v": "kling/kling-v3",
            "target_duration": 30,
            "episodes": [{"episode": 1, "title": "", "script_file": "ep1.json"}],
        }
        scripts = {
            "ep1.json": _make_reference_video_script(
                1,
                "ad",
                [("E1U1", 4), ("E1U2", 6)],
            )
        }

        result = await service.compute(project_data, scripts, project_name="ad-ref")

        segments = result["episodes"][0]["segments"]
        assert [segment["segment_id"] for segment in segments] == ["E1U1", "E1U2"]
        assert [segment["duration_seconds"] for segment in segments] == [4, 6]
        for segment in segments:
            assert segment["estimate"]["image"] == {}
            assert segment["estimate"]["audio"] == {}
            assert segment["estimate"]["video"]
        assert result["project_totals"]["estimate"].get("image", {}) == {}
        assert result["project_totals"]["estimate"]["video"]

    async def test_narration_reference_video_produces_nonzero_video_estimate(self, db_factory):
        """Video estimate for narration + reference_video episodes should not always be 0 (`get_storyboard_items`
        always returns an empty list for that generation_mode; the old estimate loop iterated it and so never computed
        video cost).

        The unit itself is the display granularity (``Shot`` has no own ID), so segment_id is the unit_id directly,
        unlike the ad path which spreads back to member shots.
        """
        resolver = ConfigResolver(db_factory)
        service = CostEstimationService(resolver, db_factory)

        project_data = {
            "title": "Narration",
            "content_mode": "narration",
            "generation_mode": "reference_video",
            "video_provider_i2v": "kling/kling-v3",
            "target_duration": 30,
            "episodes": [{"episode": 1, "title": "", "script_file": "ep1.json"}],
        }
        scripts = {"ep1.json": _make_reference_video_script(1, "narration", [("E1U1", 6), ("E1U2", 8)])}

        result = await service.compute(project_data, scripts, project_name="narration-ref")

        segments = result["episodes"][0]["segments"]
        assert [seg["segment_id"] for seg in segments] == ["E1U1", "E1U2"]
        assert [seg["duration_seconds"] for seg in segments] == [6, 8]
        for seg in segments:
            assert seg["estimate"]["image"] == {}
            assert seg["estimate"]["audio"] == {}
            assert seg["estimate"]["video"]
        assert result["project_totals"]["estimate"].get("image", {}) == {}
        assert result["project_totals"]["estimate"]["video"]

    async def test_drama_reference_video_actual_cost_matches_unit_id(self, db_factory):
        """The actual side matches directly by unit_id with no split: the accounting resource_id of reference_videos is
        the unit_id, the same identity as the segment_id output by this path.
        """
        resolver = ConfigResolver(db_factory)
        service = CostEstimationService(resolver, db_factory)

        await _seed_call(
            db_factory,
            "drama-ref-actual",
            "video",
            "veo-3.1",
            provider="veo",
            segment_id="E1U1",
            cost_amount=0.8,
            currency="USD",
        )

        project_data = {
            "title": "Drama",
            "content_mode": "drama",
            "generation_mode": "reference_video",
            "target_duration": 30,
            "episodes": [{"episode": 1, "title": "", "script_file": "ep1.json"}],
        }
        scripts = {"ep1.json": _make_reference_video_script(1, "drama", [("E1U1", 8)])}

        result = await service.compute(project_data, scripts, project_name="drama-ref-actual")

        segments = result["episodes"][0]["segments"]
        assert segments[0]["segment_id"] == "E1U1"
        assert segments[0]["actual"]["video"]["USD"] == pytest.approx(0.8)
        assert result["episodes"][0]["totals"]["actual"]["video"]["USD"] == pytest.approx(0.8)
        assert result["project_totals"]["actual"]["video"]["USD"] == pytest.approx(0.8)

    async def test_narration_reference_video_estimate_uses_rounded_up_unit_duration(self, db_factory, monkeypatch):
        """A unit rounded up to a slot: the estimate uses the slotted seconds (6s), not the script's raw total (5s).

        With no resolution set, Veo 3.1 requests carry no resolution, and a unit without reference images takes slots
        from the full set [4, 6, 8].
        """
        priced_durations: list[int | None] = []
        original = cost_estimation.price_builtin_call

        def _spy(*, model, media_type, requests, **kwargs):
            if media_type == "video":
                priced_durations.append(requests[0].dimensions["duration"])
            return original(model=model, media_type=media_type, requests=requests, **kwargs)

        monkeypatch.setattr(cost_estimation, "price_builtin_call", _spy)

        resolver = ConfigResolver(db_factory)
        service = CostEstimationService(resolver, db_factory)

        project_data = {
            "title": "Narration",
            "content_mode": "narration",
            "generation_mode": "reference_video",
            "video_provider_i2v": "gemini-aistudio/veo-3.1-generate-preview",
            "target_duration": 30,
            "episodes": [{"episode": 1, "title": "", "script_file": "ep1.json"}],
        }
        scripts = {"ep1.json": _make_reference_video_script(1, "narration", [("E1U1", 5)])}

        rounded = await service.compute(project_data, scripts, project_name="narration-ref-round")

        seg = rounded["episodes"][0]["segments"][0]
        assert seg["segment_id"] == "E1U1"
        assert seg["duration_seconds"] == 5
        assert seg["estimate"]["video"]
        assert seg["request_projection"]["request_duration"] == 6
        assert priced_durations == [6]
        assert seg["estimate"]["video"] == rounded["episodes"][0]["totals"]["estimate"]["video"]

    async def test_reference_video_quote_is_identical_for_tts_and_post_production_projects(
        self, db_factory, monkeypatch
    ):
        """Narration delivery mode does not affect the video request: the same unit gets the same slot and quote under
        use_tts and post_production projects.
        """
        request_facts = fake_reference_request_facts(
            durations=(4, 8, 12),
            provider_id="grok",
            model_id="grok-imagine-video",
            max_reference_images=4,
            resolution="720p",
        )
        monkeypatch.setattr(
            "server.services.admission.cost_estimation.configured_reference_request_facts",
            lambda _project, _resolver: request_facts,
        )
        service = CostEstimationService(ConfigResolver(db_factory), db_factory)
        scripts = {"ep1.json": _make_reference_video_script(1, "narration", [("E1U1", 5)])}

        async def _segment(narration_delivery: str) -> dict:
            project_data = {
                "title": "Narration",
                "content_mode": "narration",
                "generation_mode": "reference_video",
                "video_provider_i2v": "grok/grok-imagine-video",
                "narration_delivery": narration_delivery,
                "audio_backend": "dashscope/qwen3-tts-flash",
                "episodes": [{"episode": 1, "title": "", "script_file": "ep1.json"}],
            }
            result = await service.compute(project_data, scripts, project_name=f"delivery-{narration_delivery}")
            return result["episodes"][0]["segments"][0]

        use_tts = await _segment("use_tts")
        post_production = await _segment("post_production")

        assert use_tts["request_projection"] == post_production["request_projection"]
        assert use_tts["request_projection"]["request_duration"] == 8
        assert "request_cost" not in use_tts["request_projection"]
        assert use_tts["estimate"]["video"] == post_production["estimate"]["video"] == {"USD": pytest.approx(0.56)}

    async def test_reference_video_estimate_blocks_when_duration_metadata_is_empty(self, db_factory, monkeypatch):
        request_facts = fake_reference_request_facts(
            durations=(),
            provider_id="kling",
            model_id="kling-v3",
            max_reference_images=4,
            resolution="1080p",
        )
        monkeypatch.setattr(
            "server.services.admission.cost_estimation.configured_reference_request_facts",
            lambda _project, _resolver: request_facts,
        )
        resolver = ConfigResolver(db_factory)
        service = CostEstimationService(resolver, db_factory)
        project_data = {
            "title": "Narration",
            "content_mode": "narration",
            "generation_mode": "reference_video",
            "episodes": [{"episode": 1, "title": "", "script_file": "ep1.json"}],
        }
        scripts = {"ep1.json": _make_reference_video_script(1, "narration", [("E1U1", 5)])}

        result = await service.compute(project_data, scripts, project_name="missing-duration-metadata")

        segment = result["episodes"][0]["segments"][0]
        assert segment["estimate"]["video"] == {}
        assert segment["request_projection"]["request_duration"] is None
        assert segment["request_projection"]["problems"] == [
            {
                "code": "reference_supported_durations_missing",
                "blocking": True,
                "unit_id": "E1U1",
                "locations": [{"path": ["duration_seconds"], "line": None}],
                "params": {"provider": "kling", "model": "kling-v3"},
                "action": "configure_video_model",
            }
        ]

    async def test_reference_route_gives_no_estimate_for_mismatched_storyboard_script(self, db_factory):
        """A mismatched script (shot skeleton) under a reference-to-video project produces no estimate: that episode
        cannot be generated in the current generation mode at all.

        Estimation and execution share one axis: generation refuses such legacy mixed episodes outright and requires a
        re-split, so estimation honestly gives zero rather than imagining a shot path for it.
        """
        resolver = ConfigResolver(db_factory)
        service = CostEstimationService(resolver, db_factory)

        project_data = {
            "title": "Narration",
            "content_mode": "narration",
            "generation_mode": "reference_video",
            "video_provider_i2v": "kling/kling-v3",
            "target_duration": 30,
            "episodes": [{"episode": 1, "title": "", "script_file": "ep1.json"}],
        }
        scripts = {
            "ep1.json": {
                "episode": 1,
                "title": "Episode 1",
                "content_mode": "narration",
                "duration_seconds": 10,
                "novel": {"title": "t", "chapter": "c"},
                "segments": [
                    {"segment_id": "E1S1", "duration": 5, "narration": "n1", "visual_prompt": "v1"},
                    {"segment_id": "E1S2", "duration": 5, "narration": "n2", "visual_prompt": "v2"},
                ],
            }
        }

        result = await service.compute(project_data, scripts, project_name="narration-mismatched")

        assert result["episodes"][0]["segments"] == []
        assert not result["project_totals"]["estimate"]["video"]

    async def test_reference_route_estimates_units_ignoring_residual_segments(self, db_factory):
        """Reference-to-video projects estimate by units; residual segments in the script take no part: generation mode
        decides the path, shape does not vote.
        """
        resolver = ConfigResolver(db_factory)
        service = CostEstimationService(resolver, db_factory)

        project_data = {
            "title": "Narration",
            "content_mode": "narration",
            "generation_mode": "reference_video",
            "video_provider_i2v": "kling/kling-v3",
            "target_duration": 30,
            "episodes": [{"episode": 1, "title": "", "script_file": "ep1.json"}],
        }
        script = _make_reference_video_script(1, "narration", [("E1U1", 6)])
        script["segments"] = [
            {"segment_id": "E1S1", "duration_seconds": 5, "narration": "n1", "visual_prompt": "v1"},
        ]
        scripts = {"ep1.json": script}

        result = await service.compute(project_data, scripts, project_name="narration-residual-segments")

        segments = result["episodes"][0]["segments"]
        assert [seg["segment_id"] for seg in segments] == ["E1U1"]
        assert result["project_totals"]["estimate"]["video"]

    async def test_storyboard_route_gives_no_estimate_for_mismatched_unit_script(self, db_factory):
        """A mismatched script (video_units skeleton) under a storyboard-to-video project produces no estimate:
        estimation follows only the project's generation mode.
        """
        resolver = ConfigResolver(db_factory)
        service = CostEstimationService(resolver, db_factory)

        project_data = {
            "title": "Narration",
            "content_mode": "narration",
            "generation_mode": "storyboard",
            "target_duration": 30,
            "episodes": [{"episode": 1, "title": "", "script_file": "ep1.json"}],
        }
        scripts = {"ep1.json": _make_reference_video_script(1, "narration", [("E1U1", 6)])}

        result = await service.compute(project_data, scripts, project_name="narration-mismatched-units")

        assert result["episodes"][0]["segments"] == []
        assert not result["project_totals"]["estimate"]["video"]

    async def test_narration_reference_video_estimate_skips_unenqueueable_units(self, db_factory):
        """Units with an empty or whitespace-only body cannot be enqueued (``video_batch_admission.reference_unit_task_spec``
        rejects empty bodies outright, and ``TaskSpec.from_request`` likewise rejects empty prompts), so such units
        produce no new estimate; but the whole unit must still stay in the result and in the totals: not being
        enqueueable affects only whether a new estimate is made, not whether the unit was ever generated. A unit with
        actual cost (generated successfully, later edited to an empty body) must not have its historical spend vanish
        from the total.
        """
        resolver = ConfigResolver(db_factory)
        service = CostEstimationService(resolver, db_factory)

        project_data = {
            "title": "Narration",
            "content_mode": "narration",
            "generation_mode": "reference_video",
            "video_provider_i2v": "kling/kling-v3",
            "target_duration": 30,
            "episodes": [{"episode": 1, "title": "", "script_file": "ep1.json"}],
        }
        script = _make_reference_video_script(1, "narration", [("E1U1", 6)])
        script["video_units"].append(
            {
                "unit_id": "E1U2",
                "text": "",
                "needs_replan": True,
                "duration_seconds": 5,
                "generated_assets": {"video_clip": None, "status": "pending"},
            }
        )
        script["video_units"].append(
            {
                "unit_id": "E1U3",
                "text": "   ",
                "duration_seconds": 5,
                "generated_assets": {"video_clip": None, "status": "pending"},
            }
        )
        scripts = {"ep1.json": script}
        await _seed_call(
            db_factory,
            "narration-unenqueueable-units",
            "video",
            "veo-3.1-lite-generate-preview",
            segment_id="E1U2",
            cost_amount=1.23,
            currency="USD",
        )

        result = await service.compute(project_data, scripts, project_name="narration-unenqueueable-units")

        segments = result["episodes"][0]["segments"]
        assert [seg["segment_id"] for seg in segments] == ["E1U1", "E1U2", "E1U3"]
        by_id = {seg["segment_id"]: seg for seg in segments}
        assert by_id["E1U2"]["estimate"]["video"] == {}
        assert by_id["E1U2"]["actual"]["video"] == {"USD": 1.23}
        assert by_id["E1U3"]["estimate"]["video"] == {}
        assert result["project_totals"]["actual"]["video"] == {"USD": 1.23}

    async def test_reference_video_estimate_skips_replan_unit_but_keeps_actual(self, db_factory):
        resolver = ConfigResolver(db_factory)
        service = CostEstimationService(resolver, db_factory)
        project_data = {
            "title": "Ad",
            "content_mode": "ad",
            "generation_mode": "reference_video",
            "target_duration": 30,
            "episodes": [{"episode": 1, "title": "", "script_file": "ep1.json"}],
        }
        script = _make_reference_video_script(1, "ad", [("E1U1", 6)])
        script["video_units"][0]["needs_replan"] = True
        await _seed_call(
            db_factory,
            "ad-replan-cost",
            "video",
            "veo-3.1-lite-generate-preview",
            segment_id="E1U1",
            cost_amount=1.23,
            currency="USD",
        )

        result = await service.compute(project_data, {"ep1.json": script}, project_name="ad-replan-cost")

        segment = result["episodes"][0]["segments"][0]
        assert segment["estimate"]["video"] == {}
        assert segment["actual"]["video"] == {"USD": 1.23}
        assert result["project_totals"]["actual"]["video"] == {"USD": 1.23}

    async def test_narration_reference_video_estimate_skips_unit_with_malformed_duration(self, db_factory):
        """Scripts edited by the Agent or externally may contain a non-numeric ``duration_seconds`` (string, list, dict,
        etc.). The video tool's enqueue precheck (``server/media_tools/videos.py``) catches ``ValueError`` per unit and
        skips it; estimation must follow the same tolerance: one unit's dirty duration must not 500 the whole project
        estimate and drag down other normal episodes, and other normal units must still produce estimates.
        """
        resolver = ConfigResolver(db_factory)
        service = CostEstimationService(resolver, db_factory)

        project_data = {
            "title": "Narration",
            "content_mode": "narration",
            "generation_mode": "reference_video",
            "video_provider_i2v": "kling/kling-v3",
            "target_duration": 30,
            "episodes": [{"episode": 1, "title": "", "script_file": "ep1.json"}],
        }
        script = _make_reference_video_script(1, "narration", [("E1U1", 6), ("E1U2", 8), ("E1U3", 8)])
        script["video_units"][0]["duration_seconds"] = "bad"
        script["video_units"][1]["duration_seconds"] = ["not", "a", "number"]

        result = await service.compute(project_data, {"ep1.json": script}, project_name="narration-bad-duration")

        segments = result["episodes"][0]["segments"]
        assert [seg["segment_id"] for seg in segments] == ["E1U1", "E1U2", "E1U3"]
        assert segments[0]["estimate"]["video"] == {}
        assert segments[1]["estimate"]["video"] == {}
        assert segments[2]["estimate"]["video"]

    async def test_narration_reference_video_estimate_skips_unit_with_non_string_text(self, db_factory):
        """Scripts edited by the Agent or externally may raw-write ``text`` as a non-string truthy value (e.g.
        ``true``/``1``). That value raises ``TypeError`` during prompt concatenation, so it must be type-checked
        first, otherwise a single dirty entry 500s the whole project estimate.
        """
        resolver = ConfigResolver(db_factory)
        service = CostEstimationService(resolver, db_factory)

        project_data = {
            "title": "Narration",
            "content_mode": "narration",
            "generation_mode": "reference_video",
            "video_provider_i2v": "kling/kling-v3",
            "target_duration": 30,
            "episodes": [{"episode": 1, "title": "", "script_file": "ep1.json"}],
        }
        script = _make_reference_video_script(1, "narration", [("E1U1", 6), ("E1U2", 8)])
        script["video_units"][0]["text"] = True

        result = await service.compute(project_data, {"ep1.json": script}, project_name="narration-non-string-text")

        segments = result["episodes"][0]["segments"]
        assert [seg["segment_id"] for seg in segments] == ["E1U1", "E1U2"]
        assert segments[0]["estimate"]["video"] == {}
        assert segments[1]["estimate"]["video"]

    async def test_narration_reference_video_estimate_rejects_non_string_unit_id(self, db_factory):
        """Scripts edited by the Agent or externally may raw-write ``unit_id`` as a non-string truthy value (e.g.
        number/boolean). At enqueue execution (``execute_reference_video_task``) the unit is located by comparing the
        string resource_id with the script's raw (unconverted) value, and the type mismatch causes "unit not found";
        if the estimate str()-converted the value and billed normally, it would show a cost that can never actually
        run, so only values that are strings originally are priced.
        """
        resolver = ConfigResolver(db_factory)
        service = CostEstimationService(resolver, db_factory)

        project_data = {
            "title": "Narration",
            "content_mode": "narration",
            "generation_mode": "reference_video",
            "video_provider_i2v": "kling/kling-v3",
            "target_duration": 30,
            "episodes": [{"episode": 1, "title": "", "script_file": "ep1.json"}],
        }
        script = _make_reference_video_script(1, "narration", [("E1U1", 6), ("E1U2", 8)])
        script["video_units"][0]["unit_id"] = 1

        result = await service.compute(project_data, {"ep1.json": script}, project_name="narration-non-str-unit-id")

        segments = result["episodes"][0]["segments"]
        assert [seg["segment_id"] for seg in segments] == ["E1U2"]
        assert segments[0]["estimate"]["video"]

    async def test_narration_reference_video_estimate_handles_token_priced_video_model(self, db_factory):
        """Token-billed video models (Ark/Seedance) must also produce a non-zero video estimate.

        The reference-to-video estimate passes only ``duration_seconds``; unless video tokens are estimated by the
        channel formula, a token-priced price table cannot compute without usage.
        """
        resolver = ConfigResolver(db_factory)
        service = CostEstimationService(resolver, db_factory)

        project_data = {
            "title": "Narration",
            "content_mode": "narration",
            "generation_mode": "reference_video",
            "video_backend": "ark/doubao-seedance-2-0-mini-260615",
            "target_duration": 30,
            "episodes": [{"episode": 1, "title": "", "script_file": "ep1.json"}],
        }
        scripts = {"ep1.json": _make_reference_video_script(1, "narration", [("E1U1", 6)])}

        result = await service.compute(project_data, scripts, project_name="narration-ark-token")

        segments = result["episodes"][0]["segments"]
        assert segments[0]["segment_id"] == "E1U1"
        assert segments[0]["estimate"]["video"]
        assert result["project_totals"]["estimate"]["video"]

    async def test_empty_episodes(self, db_factory):
        resolver = ConfigResolver(db_factory)
        service = CostEstimationService(resolver, db_factory)

        result = await service.compute(
            {"title": "T", "content_mode": "narration", "episodes": []}, {}, project_name="p"
        )

        assert result["episodes"] == []
        assert result["project_totals"]["estimate"] == {}

    async def test_cost_estimation_uses_t2i_default_when_split_fields_present(self, db_factory):
        """When the project has only image_provider_t2i, cost estimation uses that value (T2I is the cost estimation anchor)."""
        resolver = ConfigResolver(db_factory)
        service = CostEstimationService(resolver, db_factory)

        project_data = {
            "title": "Test",
            "content_mode": "narration",
            "image_provider_t2i": "openai/gpt-image-1",
            "image_provider_i2i": "openai/gpt-image-1-edit",
            "episodes": [],
        }

        result = await service.compute(project_data, {}, project_name="test_split")

        # T2I field should be the canonical image cost estimation anchor
        assert result["models"]["image"]["provider"] == "openai"
        assert result["models"]["image"]["model"] == "gpt-image-1"

    async def test_cost_estimation_no_image_provider_falls_back_to_resolver(self, db_factory):
        """When the project has no image_provider_t2i, cost_estimation no longer falls back to I2I or legacy on its own
        (legacy is handled by the lazy upgrade in ProjectManager.load_project; I2I and T2I are orthogonal capability
        slots and substituting one for the other prices wrongly). Without a T2I field the resolver default is used.
        """
        resolver = ConfigResolver(db_factory)
        service = CostEstimationService(resolver, db_factory)

        project_data = {
            "title": "Test",
            "content_mode": "narration",
            # # Only i2i and legacy fields: cost_estimation should ignore them and fall to the resolver default
            "image_provider_i2i": "openai/gpt-image-1-edit",
            "image_backend": "gemini/gemini-2.0-flash-preview-image-generation",
            "episodes": [],
        }

        result = await service.compute(project_data, {}, project_name="test_no_t2i")

        # # Positive lock: a project with no T2I field goes through the resolver; an empty DB has no image provider, so
        # # cost_estimation takes the except branch and returns ("unknown", "unknown").
        # # This contract also rules out the i2i slot (gpt-image-1-edit) and legacy (gemini-2.0-...).
        assert result["models"]["image"]["provider"] == "unknown"
        assert result["models"]["image"]["model"] == "unknown"

    async def test_cost_estimation_does_not_hide_unexpected_identity_error(self, db_factory, monkeypatch):
        """意外的程序错误应暴露，而不是作为能力不可用生成伪报价。"""
        resolver = ConfigResolver(db_factory)
        service = CostEstimationService(resolver, db_factory)

        from tests.fakes import use_video_read_bucket

        async def _raise(self, project, bucket, *, payload=None):
            raise RuntimeError("boom")

        use_video_read_bucket(monkeypatch, _raise)

        project_data = {
            "title": "Test",
            "content_mode": "narration",
            "episodes": [],
        }

        with pytest.raises(RuntimeError, match="boom"):
            await service.compute(project_data, {}, project_name="test_resolution_exc")

    @pytest.mark.parametrize(
        ("video_backend", "configured_generate_audio", "expected_usd"),
        [
            ("gemini-aistudio/veo-3.1-lite-generate-preview", True, 0.05),
            ("gemini-aistudio/veo-3.1-lite-generate-preview", False, 0.05),
            ("gemini-vertex/veo-3.1-fast-generate-001", True, 0.10),
            ("gemini-vertex/veo-3.1-fast-generate-001", False, 0.08),
        ],
    )
    async def test_video_estimate_generate_audio_by_provider(
        self, db_factory, video_backend, configured_generate_audio, expected_usd
    ):
        """Cost estimates match the provider's actual billing for every (provider, audio switch) combination.

        The project switch is given directly in the loaded project dict, verifying capability resolution does not
        depend on the on-disk project file a second time.
        """

        resolver = ConfigResolver(db_factory)
        service = CostEstimationService(resolver, db_factory)

        project_data = {
            "title": "Test",
            "content_mode": "narration",
            "video_backend": video_backend,
            "video_generate_audio": configured_generate_audio,
            "episodes": [{"episode": 1, "title": "Ep1", "script_file": "ep1.json"}],
        }
        scripts = {"ep1.json": _make_script(1, ["E1S001"], [1])}

        result = await service.compute(project_data, scripts, project_name="test")

        seg = result["episodes"][0]["segments"][0]
        assert seg["estimate"]["video"]["USD"] == pytest.approx(expected_usd)

    async def test_kling_reference_model_estimate_uses_effective_silent_tier(self, db_factory):
        """Reference-capable models produce no human voice; even if the project switch is true, the estimate should match
        the silent tier the backend settles at.
        """
        service = CostEstimationService(ConfigResolver(db_factory), db_factory)
        project_data = {
            "title": "Test",
            "content_mode": "narration",
            "video_backend": "kling/kling-video-o1",
            "video_generate_audio": True,
            "episodes": [{"episode": 1, "title": "Ep1", "script_file": "ep1.json"}],
        }

        result = await service.compute(
            project_data, {"ep1.json": _make_script(1, ["E1S001"], [5])}, project_name="test"
        )

        # # kling-video-o1 defaults to std: silent CNY 0.6/s; wrongly following the project switch would use audible CNY 0.8/s.
        assert result["episodes"][0]["segments"][0]["estimate"]["video"]["CNY"] == pytest.approx(3.0)

    async def test_disabled_custom_video_model_estimate_reports_unknown(self, db_factory):
        """Estimate model identity follows the same rule as execution: after the project model is disabled, the per-task-
        type bucket resolution gate counts it as a dangling reference, rather than pricing with that provider's default
        enabled model; the user never chose that model and execution will not use it either (``docs/adr/0054``).
        """
        from lib.db.repositories.custom_provider_repo import CustomProviderRepository

        async with db_factory() as session:
            await CustomProviderRepository(session).create_provider(
                display_name="Custom",
                discovery_format="openai",
                base_url="https://api.example.com",
                api_key="k",
                models=[
                    {
                        "model_id": "disabled",
                        "display_name": "Disabled",
                        "endpoint": "openai-video",
                        "is_enabled": False,
                        "entry_binding": "kuaishou/kling-v2-6",
                        "multiplier": 30.0,
                    },
                    {
                        "model_id": "runtime",
                        "display_name": "Runtime",
                        "endpoint": "openai-video",
                        "is_enabled": True,
                        "is_default": True,
                        "entry_binding": "kuaishou/kling-v2-6",
                    },
                ],
            )
            await session.commit()

        service = CostEstimationService(ConfigResolver(db_factory), db_factory)
        project_data = {
            "title": "Test",
            "content_mode": "narration",
            "video_backend": "custom-1/disabled",
            "episodes": [{"episode": 1, "title": "Ep1", "script_file": "ep1.json"}],
        }

        result = await service.compute(
            project_data, {"ep1.json": _make_script(1, ["E1S001"], [6])}, project_name="test-custom-fallback"
        )

        assert result["models"]["video"] == {"provider": "unknown", "model": "unknown"}
        # # When identity cannot be resolved, fall back to the generic catalog price, priced neither by the disabled model
        # # (Kling 2.6 720p 0.3/s x 6 s x 30 -> 54.0) nor by the provider's default enabled model (0.3/s x 6 s -> 1.8)
        video_estimate = result["episodes"][0]["segments"][0]["estimate"]["video"]
        assert video_estimate.get("CNY") != pytest.approx(1.8)
        assert video_estimate.get("CNY") != pytest.approx(54.0)

    @pytest.mark.parametrize(
        ("generation_mode", "expected_model"),
        [("storyboard", "kling-v3"), ("reference_video", "kling-v3-omni")],
    )
    async def test_estimate_resolves_video_model_by_generation_mode_bucket(
        self, db_factory, generation_mode, expected_model
    ):
        """Estimation picks the bucket and model by generation_mode, the same source as execution charging: switching
        mode switches to the other bucket's prices.
        """
        service = CostEstimationService(ConfigResolver(db_factory), db_factory)
        project_data = {
            "title": "Test",
            "content_mode": "narration",
            "generation_mode": generation_mode,
            "video_provider_i2v": "kling/kling-v3",
            "video_provider_r2v": "kling/kling-v3-omni",
            "episodes": [],
        }

        result = await service.compute(project_data, {}, project_name="test-video-bucket")

        assert result["models"]["video"] == {"provider": "kling", "model": expected_model}

    async def test_unit_duration_slots_come_from_the_r2v_bucket_model(self, db_factory, monkeypatch):
        """Slot selection and pricing for a unit with reference images read the same model: both land in the r2v bucket.

        If slot selection wrongly used the i2v bucket, a 5-second unit would stay at 5 seconds per kling's [5, 10],
        then be priced at the r2v bucket's Veo unit price; while execution requests 8 seconds per Veo's slots (with
        reference images only 8 s is accepted), so the estimated and charged amounts would not match.
        """
        priced: list[tuple[str | None, int | None]] = []
        original = cost_estimation.price_builtin_call

        def _spy(*, model, media_type, requests, **kwargs):
            if media_type == "video":
                priced.append((model, requests[0].dimensions["duration"]))
            return original(model=model, media_type=media_type, requests=requests, **kwargs)

        monkeypatch.setattr(cost_estimation, "price_builtin_call", _spy)

        service = CostEstimationService(ConfigResolver(db_factory), db_factory)
        project_data = {
            "title": "Narration",
            "content_mode": "narration",
            "generation_mode": "reference_video",
            "target_duration": 30,
            "video_provider_i2v": "kling/kling-v3",
            "video_provider_r2v": "gemini-aistudio/veo-3.1-generate-preview",
            "characters": {"A": {"name": "A"}},
            "episodes": [{"episode": 1, "title": "", "script_file": "ep1.json"}],
        }
        scripts = {"ep1.json": _make_reference_video_script(1, "narration", [("E1U1", 5)])}
        scripts["ep1.json"]["video_units"][0]["text"] = "@[A] 走进房间"

        await service.compute(project_data, scripts, project_name="r2v-duration-slots")

        assert priced == [("veo-3.1-generate-preview", 8)]

    async def test_degenerate_unit_prices_by_i2v_bucket_model(self, db_factory, monkeypatch):
        """A degenerate unit without reference images downgrades to the i2v bucket: slot selection and pricing both read
        the i2v bucket model.

        Execution resolves the model for empty-reference shots by the i2v bucket (not sending them to the r2v model that
        rejects empty references); if the estimate still used the r2v bucket's Veo slots (only 8 s) and price, it would
        not match the actual kling 5-second charge.
        """
        priced: list[tuple[str | None, int | None]] = []
        original = cost_estimation.price_builtin_call

        def _spy(*, model, media_type, requests, **kwargs):
            if media_type == "video":
                priced.append((model, requests[0].dimensions["duration"]))
            return original(model=model, media_type=media_type, requests=requests, **kwargs)

        monkeypatch.setattr(cost_estimation, "price_builtin_call", _spy)

        service = CostEstimationService(ConfigResolver(db_factory), db_factory)
        project_data = {
            "title": "Narration",
            "content_mode": "narration",
            "generation_mode": "reference_video",
            "target_duration": 30,
            "video_provider_i2v": "kling/kling-v3",
            "video_provider_r2v": "gemini-aistudio/veo-3.1-generate-preview",
            "episodes": [{"episode": 1, "title": "", "script_file": "ep1.json"}],
        }
        scripts = {"ep1.json": _make_reference_video_script(1, "narration", [("E1U1", 5)])}

        await service.compute(project_data, scripts, project_name="i2v-degenerate-unit")

        assert priced == [("kling-v3", 5)]

    async def test_all_episodes_priced_by_the_project_route_bucket(self, db_factory, monkeypatch):
        """The whole project uses one generation mode and one bucket: pricing does not diverge per episode, nor is it
        skewed by one episode's script shape.

        The project generation mode is storyboard and ep2 is a mismatched video_units skeleton: it produces no estimate
        (generation would refuse it and require a re-split), let alone pulling the estimate into the r2v bucket.
        """
        priced_models: list[str | None] = []
        original = cost_estimation.price_builtin_call

        def _spy(*, model, media_type, requests, **kwargs):
            if media_type == "video":
                priced_models.append(model)
            return original(model=model, media_type=media_type, requests=requests, **kwargs)

        monkeypatch.setattr(cost_estimation, "price_builtin_call", _spy)

        service = CostEstimationService(ConfigResolver(db_factory), db_factory)
        project_data = {
            "title": "Narration",
            "content_mode": "narration",
            "generation_mode": "storyboard",
            "target_duration": 30,
            "video_provider_i2v": "kling/kling-v3",
            "video_provider_r2v": "kling/kling-v3-omni",
            "episodes": [
                {"episode": 1, "title": "", "script_file": "ep1.json"},
                {"episode": 2, "title": "", "script_file": "ep2.json"},
            ],
        }
        scripts = {
            "ep1.json": _make_script(1, ["E1S001"], [6]),
            "ep2.json": _make_reference_video_script(2, "narration", [("E2U1", 6)]),
        }

        result = await service.compute(project_data, scripts, project_name="per-episode-bucket")

        # # Only ep1, whose skeleton matches the generation mode, produces an estimate, priced at the i2v bucket of the
        # # project generation mode.
        assert priced_models == ["kling-v3"]
        assert result["episodes"][1]["segments"] == []
        assert result["models"]["video"] == {"provider": "kling", "model": "kling-v3"}

    @pytest.mark.parametrize(
        ("text", "expected_model"),
        [("@[A] 走进房间", "kling-v3-omni"), ("空镜头", "kling-v3")],
    )
    async def test_ad_reference_route_prices_by_unit_reference_bucket(
        self, db_factory, monkeypatch, text, expected_model
    ):
        """Ad reference-to-video prices per unit by the bucket of its currently usable reference images: with images ->
        r2v, without -> i2v.

        Reference-to-video episodes actually enqueue reference-to-video tasks; execution downgrades video units without
        reference images to the i2v bucket when resolving the model, so pricing must bucket by the same rule.
        """
        priced_models: list[str | None] = []
        original = cost_estimation.price_builtin_call

        def _spy(*, model, media_type, requests, **kwargs):
            if media_type == "video":
                priced_models.append(model)
            return original(model=model, media_type=media_type, requests=requests, **kwargs)

        monkeypatch.setattr(cost_estimation, "price_builtin_call", _spy)

        service = CostEstimationService(ConfigResolver(db_factory), db_factory)
        project_data = {
            "title": "Ad",
            "content_mode": "ad",
            "generation_mode": "reference_video",
            "target_duration": 30,
            "video_provider_i2v": "kling/kling-v3",
            "video_provider_r2v": "kling/kling-v3-omni",
            "characters": {"A": {"name": "A"}},
            "episodes": [{"episode": 1, "title": "", "script_file": "ep1.json"}],
        }
        script = _make_reference_video_script(1, "ad", [("E1U1", 6)])
        script["video_units"][0]["text"] = text
        scripts = {"ep1.json": script}

        await service.compute(project_data, scripts, project_name="ad-reference-route-bucket")

        assert priced_models == [expected_model]

    async def test_custom_provider_estimates_use_the_matched_entry_prices(self, db_factory):
        """Custom provider estimate: image/video/audio priced by the matching entry's price table x multiplier, the same
        source as actual accounting.
        """
        from lib.db.repositories.custom_provider_repo import CustomProviderRepository

        async with db_factory() as session:
            await CustomProviderRepository(session).create_provider(
                display_name="Custom",
                discovery_format="openai",
                base_url="https://api.example.com",
                api_key="k",
                models=[
                    {
                        "model_id": "img",
                        "display_name": "Img",
                        "endpoint": "openai-images",
                        "entry_binding": "xai/grok-imagine-image",
                    },
                    {
                        "model_id": "relay/kling-v2-6",
                        "display_name": "Vid",
                        "endpoint": "openai-video",
                        "capability_overrides": {"durations": [6], "audio_track": "always_off"},
                        "multiplier": 0.5,
                    },
                    {
                        "model_id": "aud",
                        "display_name": "Aud",
                        "endpoint": "openai-tts",
                        "entry_binding": "minimax/speech-2.8-turbo",
                    },
                ],
            )
            await session.commit()

        resolver = ConfigResolver(db_factory)
        service = CostEstimationService(resolver, db_factory)

        project_data = {
            "title": "Test",
            "content_mode": "narration",
            "image_provider_t2i": "custom-1/img",
            "video_backend": "custom-1/relay/kling-v2-6",
            "narration_delivery": "use_tts",
            "audio_backend": "custom-1/aud",
            "narration_voice": "alloy",
            "episodes": [{"episode": 1, "title": "Ep1", "script_file": "ep1.json"}],
        }
        script = _make_script(1, ["E1S001"], [6])
        script["segments"][0]["novel_text"] = "字" * 10000
        scripts = {"ep1.json": script}

        result = await service.compute(project_data, scripts, project_name="test-custom")

        assert result["models"]["image"] == {"provider": "custom-1", "model": "img"}
        seg = result["episodes"][0]["segments"][0]
        assert seg["estimate"]["image"]["USD"] == pytest.approx(0.02)
        # # video: name matches Kling 2.6, 720p silent 0.3 CNY/s x 6 s x model multiplier 0.5 = 0.9 CNY
        assert seg["estimate"]["video"]["CNY"] == pytest.approx(0.9)
        # # audio: 10k Chinese characters counted as 2 -> 20k characters / 10k x 2.0 = 4.0 CNY
        assert seg["estimate"]["audio"]["CNY"] == pytest.approx(4.0)
        # # Episode/project totals include it too
        assert result["project_totals"]["estimate"]["video"]["CNY"] == pytest.approx(0.9)

    async def test_custom_provider_grid_estimate_uses_the_entry_price(self, db_factory):
        """Custom provider image unit price also flows through in grid mode (2K grid unit price = the entry's per-image price)."""
        from lib.db.repositories.custom_provider_repo import CustomProviderRepository

        async with db_factory() as session:
            await CustomProviderRepository(session).create_provider(
                display_name="Custom",
                discovery_format="openai",
                base_url="https://api.example.com",
                api_key="k",
                models=[
                    {
                        "model_id": "img",
                        "display_name": "Img",
                        "endpoint": "openai-images",
                        "entry_binding": "xai/grok-imagine-image",
                    },
                ],
            )
            await session.commit()

        resolver = ConfigResolver(db_factory)
        service = CostEstimationService(resolver, db_factory)

        seg_ids = [f"E1S{i:03d}" for i in range(1, 10)]
        project_data = {
            "title": "Test",
            "content_mode": "narration",
            "generation_mode": "storyboard",
            "grid_storyboard": True,
            "image_provider_t2i": "custom-1/img",
            "episodes": [{"episode": 1, "title": "Ep1", "script_file": "ep1.json"}],
        }
        scripts = {"ep1.json": _make_script(1, seg_ids, [6] * 9)}

        result = await service.compute(project_data, scripts, project_name="test-grid-custom")

        # # 9 cells form 1 grid, 0.07 USD per image spread over 9 cells
        segments = result["episodes"][0]["segments"]
        for seg in segments:
            assert seg["estimate"]["image"]["USD"] == pytest.approx(round(0.02 / 9, 6))
        assert result["episodes"][0]["totals"]["estimate"]["image"]["USD"] == pytest.approx(0.02, abs=1e-4)

    async def test_grid_estimate_counts_every_chunk_of_oversized_group(self, db_factory):
        """Groups exceeding the per-image cell limit are priced by the chunked image count, matching the grid images
        actually produced on enqueue.
        """
        from lib.db.repositories.custom_provider_repo import CustomProviderRepository
        from lib.script.grid.layout import plan_grid_chunks

        async with db_factory() as session:
            await CustomProviderRepository(session).create_provider(
                display_name="Custom",
                discovery_format="openai",
                base_url="https://api.example.com",
                api_key="k",
                models=[
                    {
                        "model_id": "img",
                        "display_name": "Img",
                        "endpoint": "openai-images",
                        "entry_binding": "xai/grok-imagine-image",
                    },
                ],
            )
            await session.commit()

        resolver = ConfigResolver(db_factory)
        service = CostEstimationService(resolver, db_factory)

        seg_ids = [f"E1S{i:03d}" for i in range(1, 13)]
        project_data = {
            "title": "Test",
            "content_mode": "narration",
            "generation_mode": "storyboard",
            "grid_storyboard": True,
            "aspect_ratio": "9:16",
            "image_provider_t2i": "custom-1/img",
            "episodes": [{"episode": 1, "title": "Ep1", "script_file": "ep1.json"}],
        }
        scripts = {"ep1.json": _make_script(1, seg_ids, [6] * 12)}

        result = await service.compute(project_data, scripts, project_name="test-grid-oversized")

        expected_grids = len(plan_grid_chunks(seg_ids, "9:16", allow_large_grid=False))
        assert expected_grids == 2
        assert result["episodes"][0]["totals"]["estimate"]["image"]["USD"] == pytest.approx(
            0.02 * expected_grids, abs=1e-4
        )

    async def test_custom_provider_without_price_degrades_to_zero(self, db_factory):
        """Custom provider model with no price found: the estimate degrades to 0 (debug log, no raise), consistent with
        the current degradation rule.
        """
        resolver = ConfigResolver(db_factory)
        service = CostEstimationService(resolver, db_factory)

        project_data = {
            "title": "Test",
            "content_mode": "narration",
            "image_provider_t2i": "custom-99/ghost",
            "episodes": [{"episode": 1, "title": "Ep1", "script_file": "ep1.json"}],
        }
        scripts = {"ep1.json": _make_script(1, ["E1S001"], [6])}

        result = await service.compute(project_data, scripts, project_name="test-noprice")

        # # Assert the resolved value is still that custom provider/model, ruling out a false positive with the same result
        # # from the resolver falling back to unknown
        assert result["models"]["image"] == {"provider": "custom-99", "model": "ghost"}
        # # Missing price -> calculate_cost returns 0, _add_cost filters it, image estimate is empty and nothing raised
        seg = result["episodes"][0]["segments"][0]
        assert seg["estimate"]["image"] == {}

    async def test_custom_provider_malformed_id_degrades_to_zero(self, db_factory):
        """Malformed custom- provider id (non-numeric suffix): parse_provider_id's ValueError must degrade to 0, not raise."""
        resolver = ConfigResolver(db_factory)
        service = CostEstimationService(resolver, db_factory)

        project_data = {
            "title": "Test",
            "content_mode": "narration",
            # write-side validation checks only the prefix, so a non-numeric suffix can still be stored
            "image_provider_t2i": "custom-abc/ghost",
            "episodes": [{"episode": 1, "title": "Ep1", "script_file": "ep1.json"}],
        }
        scripts = {"ep1.json": _make_script(1, ["E1S001"], [6])}

        result = await service.compute(project_data, scripts, project_name="test-malformed-id")

        # # Assert the resolved value is still that malformed provider/model, ruling out a false positive with the same result
        # # from the resolver falling back to unknown
        assert result["models"]["image"] == {"provider": "custom-abc", "model": "ghost"}
        seg = result["episodes"][0]["segments"][0]
        assert seg["estimate"]["image"] == {}


class TestUnpricedCosts:
    """Both the estimate and actual sides mark the parts without a price, so the UI can tell a real 0 from unknown."""

    async def test_custom_model_without_price_is_reported_on_both_sides(self, db_factory):
        from lib.db.repositories.custom_provider_repo import CustomProviderRepository

        async with db_factory() as session:
            await CustomProviderRepository(session).create_provider(
                display_name="Relay",
                discovery_format="openai",
                base_url="https://api.example.com",
                api_key="k",
                models=[
                    {"model_id": "img", "display_name": "Img", "endpoint": "openai-images"},
                    {
                        "model_id": "vid",
                        "display_name": "Vid",
                        "endpoint": "openai-video",
                        "capability_overrides": {"durations": [6]},
                        "multiplier": 0.0,
                    },
                ],
            )
            await session.commit()
        await _seed_call(
            db_factory, "test-unpriced", "image", "img", provider="custom-1", segment_id="E1S001", unpriced=True
        )
        await _seed_call(db_factory, "test-unpriced", "video", "vid", provider="custom-1", segment_id="E1S001")

        project_data = {
            "title": "Test",
            "content_mode": "narration",
            "image_provider_t2i": "custom-1/img",
            "video_provider_i2v": "custom-1/vid",
            "episodes": [{"episode": 1, "title": "Ep1", "script_file": "ep1.json"}],
        }
        scripts = {"ep1.json": _make_script(1, ["E1S001", "E1S002"], [6, 6])}

        result = await CostEstimationService(ConfigResolver(db_factory), db_factory).compute(
            project_data, scripts, project_name="test-unpriced"
        )

        unpriced_img = {"call_type": "image", "provider": "custom-1", "provider_name": "Relay", "model": "img"}
        # # Image models not matching an entry are recorded as unpriced; a video model with multiplier 0 is a real 0, not unpriced
        assert result["unpriced"]["estimate"] == [{**unpriced_img, "count": 2}]
        assert result["unpriced"]["actual"] == [{**unpriced_img, "count": 1}]
        assert result["missing_local_calls"] is False

    async def test_reference_unit_on_custom_model_without_price_is_reported(self, db_factory):
        from lib.db.repositories.custom_provider_repo import CustomProviderRepository

        async with db_factory() as session:
            await CustomProviderRepository(session).create_provider(
                display_name="Relay",
                discovery_format="openai",
                base_url="https://api.example.com",
                api_key="k",
                models=[
                    {
                        "model_id": "vid",
                        "display_name": "Vid",
                        "endpoint": "openai-video",
                        "capability_overrides": {"durations": [6]},
                    }
                ],
            )
            await session.commit()
        project_data = {
            "title": "Test",
            "content_mode": "narration",
            "generation_mode": "reference_video",
            "video_provider_i2v": "custom-1/vid",
            "episodes": [{"episode": 1, "title": "Ep1", "script_file": "ep1.json"}],
        }
        script = _make_reference_video_script(1, "narration", [("E1U1", 6), ("E1U2", 6)])

        result = await CostEstimationService(ConfigResolver(db_factory), db_factory).compute(
            project_data, {"ep1.json": script}, project_name="test-unpriced-reference"
        )

        assert result["unpriced"]["estimate"] == [
            {"call_type": "video", "provider": "custom-1", "provider_name": "Relay", "model": "vid", "count": 2}
        ]

    async def test_zero_cost_call_is_not_reported_as_unpriced(self, db_factory):
        """Unpriced means cost is NULL: a call recorded as 0 is a real 0, whether or not the model has a price."""
        await _seed_call(
            db_factory,
            "test-zero",
            "image",
            "img",
            provider="custom-1",
            segment_id="E1S001",
            cost_amount=0.0,
            currency="USD",
        )
        await _seed_call(
            db_factory, "test-zero", "video", "vid", provider="custom-1", segment_id="E1S001", unpriced=True
        )
        await _seed_call(
            db_factory, "test-zero", "video", "vid", provider="custom-1", segment_id="E1S002", unpriced=True
        )

        result = await CostEstimationService(ConfigResolver(db_factory), db_factory).compute(
            {"title": "Test", "content_mode": "narration", "episodes": []}, {}, project_name="test-zero"
        )

        assert result["unpriced"]["actual"] == [
            {"call_type": "video", "provider": "custom-1", "provider_name": "custom-1", "model": "vid", "count": 2}
        ]

    @pytest.mark.parametrize(
        ("generated", "call", "expected"),
        [
            ("asset", None, True),
            ("storyboard", None, True),
            ("asset", ("image", "success"), False),
            # # Text calls and failed media calls cannot give artifact cost; unknown spend must not become a real 0
            ("asset", ("text", "success"), True),
            ("asset", ("image", "failed"), True),
            (None, None, False),
        ],
    )
    async def test_missing_local_calls_flags_generated_media_without_call_records(
        self, db_factory, generated, call, expected
    ):
        """Without local media call records (e.g. an imported project) actual cost cannot be computed; a new project
        with nothing generated yet is a real 0.
        """
        project_name = "test-imported"
        if call is not None:
            call_type, status = call
            async with db_factory() as session:
                repo = UsageRepository(session)
                call_id = await repo.start_call(
                    project_name=project_name, call_type=call_type, model="m", provider=PROVIDER_GEMINI
                )
                await repo.finish_call(call_id, status=status, settlement=SettlementInput())
        script = _make_script(
            1,
            ["E1S001"],
            [6],
            [{"storyboard_image": "storyboards/E1S001.png"}] if generated == "storyboard" else None,
        )
        project_data = {
            "title": "Test",
            "content_mode": "narration",
            "characters": {"A": {"character_sheet": "characters/A.png" if generated == "asset" else ""}},
            "episodes": [{"episode": 1, "title": "Ep1", "script_file": "ep1.json"}],
        }

        result = await CostEstimationService(ConfigResolver(db_factory), db_factory).compute(
            project_data, {"ep1.json": script}, project_name=project_name
        )

        assert result["missing_local_calls"] is expected


class TestImageBatchEstimate:
    """Whole-batch image estimate and settlement share the same catalog lookup and calculator: usage is derived by
    the call channel from request facts.
    """

    async def test_openai_output_tokens_estimated_from_size_and_quality(self, db_factory, monkeypatch):
        from lib.catalog import query
        from server.services.admission.cost_estimation import estimate_image_batch_cost
        from tests.catalog_support import install_catalog, with_entry_facts

        bases = {"low": 16, "medium": 48, "high": 96}
        install_catalog(
            monkeypatch, with_entry_facts(query.factory_snapshot(), "openai", "gpt-image-2", output_token_bases=bases)
        )

        project = {
            "title": "T",
            "content_mode": "narration",
            "image_provider_t2i": "openai/gpt-image-2",
            "model_settings": {"openai/gpt-image-2": {"resolution": "1K"}},
        }

        estimated = await estimate_image_batch_cost(
            project, ["t2i", "t2i"], aspect_ratio="1:1", resolver=ConfigResolver(db_factory), session_factory=db_factory
        )

        # # 1K -> quality medium, 1:1 -> 1024x1024: official calculator 1756 output tokens x $30/million; prompt text tokens
        # # count as 0
        assert estimated.total == {"USD": pytest.approx(2 * 1756 * 30 / 1_000_000)}
        assert estimated.unpriced_count == 0

    async def test_openai_scaled_output_tokens_flow_into_the_batch_estimate(self, db_factory, monkeypatch):
        from arcreel_catalog_core import ScaledOutputTokenBase
        from lib.catalog import query
        from server.services.admission.cost_estimation import estimate_image_batch_cost
        from tests.catalog_support import install_catalog, with_entry_facts

        install_catalog(
            monkeypatch,
            with_entry_facts(
                query.factory_snapshot(),
                "openai",
                "gpt-image-2",
                output_token_bases={"high": 48, "xhigh": 64, "max": 96},
                output_token_scaled_bases={
                    "low": ScaledOutputTokenBase(base=16, multiplier=4.2),
                    "medium": ScaledOutputTokenBase(base=24, multiplier=3.3),
                },
            ),
        )
        project = {
            "title": "T",
            "content_mode": "narration",
            "image_provider_t2i": "openai/gpt-image-2",
            "model_settings": {"openai/gpt-image-2": {"resolution": "1K"}},
        }

        estimated = await estimate_image_batch_cost(
            project, ["t2i", "t2i"], aspect_ratio="1:1", resolver=ConfigResolver(db_factory), session_factory=db_factory
        )

        assert estimated.total == {"USD": pytest.approx(2 * 1449 * 30 / 1_000_000)}
        assert estimated.unpriced_count == 0

    async def test_openai_quality_without_any_base_stays_unpriced(self, db_factory, monkeypatch):
        """旧实例看到的 2.6 条目只有 high/xhigh/max 基数：1K（medium）记为未定价，不按 0 估。"""
        from lib.catalog import query
        from server.services.admission.cost_estimation import estimate_image_batch_cost
        from tests.catalog_support import install_catalog, with_entry_facts

        install_catalog(
            monkeypatch,
            with_entry_facts(
                query.factory_snapshot(),
                "openai",
                "gpt-image-2",
                output_token_bases={"high": 48, "xhigh": 64, "max": 96},
            ),
        )
        project = {
            "title": "T",
            "content_mode": "narration",
            "image_provider_t2i": "openai/gpt-image-2",
            "model_settings": {"openai/gpt-image-2": {"resolution": "1K"}},
        }

        estimated = await estimate_image_batch_cost(
            project, ["t2i", "t2i"], aspect_ratio="1:1", resolver=ConfigResolver(db_factory), session_factory=db_factory
        )

        assert estimated.total == {}
        assert estimated.unpriced_count == 2

    async def test_unknown_reference_count_is_unpriced_when_references_are_billed(self, db_factory):
        from server.services.admission.cost_estimation import estimate_image_batch_cost

        project = {
            "title": "T",
            "content_mode": "narration",
            "image_provider_t2i": "agnes/agnes-image-2.5-flash",
            "image_provider_i2i": "agnes/agnes-image-2.5-flash",
        }
        resolver = ConfigResolver(db_factory)

        t2i = await estimate_image_batch_cost(
            project, ["t2i"], aspect_ratio="9:16", resolver=resolver, session_factory=db_factory
        )
        assert (t2i.total, t2i.unpriced_count) == ({"USD": pytest.approx(0.01)}, 0)
        # # Image-to-image only knows it uses reference images, not how many; Agnes adds a per-image surcharge from the 4th
        # # image, so it cannot be priced
        i2i = await estimate_image_batch_cost(
            project, ["i2i"], aspect_ratio="9:16", resolver=resolver, session_factory=db_factory
        )
        assert (i2i.total, i2i.unpriced_count) == ({}, 1)
        assert i2i.to_payload() == {"estimated_cost": None, "unpriced_count": 1}

    async def test_batch_totals_the_priced_images_and_counts_the_unpriced_ones(self, db_factory):
        """In a batch, text-to-image can be priced but image-to-image cannot: the total includes only text-to-image, and
        the image-to-image count is listed as unpriced.
        """
        from server.services.admission.cost_estimation import estimate_image_batch_cost

        project = {
            "title": "T",
            "content_mode": "narration",
            "image_provider_t2i": "agnes/agnes-image-2.5-flash",
            "image_provider_i2i": "agnes/agnes-image-2.5-flash",
        }

        estimated = await estimate_image_batch_cost(
            project,
            ["t2i", "i2i", "t2i", "i2i", "i2i"],
            aspect_ratio="9:16",
            resolver=ConfigResolver(db_factory),
            session_factory=db_factory,
        )

        assert estimated.total == {"USD": pytest.approx(0.02)}
        assert estimated.unpriced_count == 3
        assert estimated.to_payload() == {"estimated_cost": {"USD": pytest.approx(0.02)}, "unpriced_count": 3}

    async def test_lane_whose_provider_cannot_be_resolved_counts_all_its_images_as_unpriced(
        self, db_factory, monkeypatch
    ):
        from lib.video_runtime.image_resolution import ImageRuntime
        from server.services.admission.cost_estimation import estimate_image_batch_cost
        from tests.fakes import use_image_read_identity

        real = ImageRuntime.read_identity

        async def resolve(self, project, bucket, *, payload=None):
            if bucket == "i2i":
                raise ValueError("没有配置图片供应商")
            return await real(self, project, bucket, payload=payload)

        use_image_read_identity(monkeypatch, resolve)
        project = {
            "title": "T",
            "content_mode": "narration",
            "image_provider_t2i": "agnes/agnes-image-2.5-flash",
        }

        estimated = await estimate_image_batch_cost(
            project,
            ["t2i", "i2i", "i2i"],
            aspect_ratio="9:16",
            resolver=ConfigResolver(db_factory),
            session_factory=db_factory,
        )

        assert estimated.total == {"USD": pytest.approx(0.01)}
        assert estimated.unpriced_count == 2

    async def test_empty_batch_has_nothing_to_price(self, db_factory):
        from server.services.admission.cost_estimation import estimate_image_batch_cost

        estimated = await estimate_image_batch_cost(
            {"title": "T"}, [], aspect_ratio="9:16", resolver=ConfigResolver(db_factory), session_factory=db_factory
        )

        assert (estimated.total, estimated.unpriced_count) == ({}, 0)


_QUALITY_TOKEN_BASES = {"low": 16, "medium": 48, "high": 96}


class TestSelectedImageQuality:
    """预估与执行取同一个生效的画质：项目存了画质、模型有画质选项时按它估输出 token（docs/adr/0104）。"""

    def _install(self, monkeypatch, *, qualities: tuple[str, ...]) -> None:
        from tests.catalog_support import with_entry_facts

        install_catalog(
            monkeypatch,
            with_entry_facts(
                catalog.factory_snapshot(),
                "openai",
                "gpt-image-2",
                output_token_bases=_QUALITY_TOKEN_BASES,
                qualities=qualities,
            ),
        )

    @staticmethod
    def _usd(tokens: int) -> float:
        return tokens * 30 / 1_000_000

    @pytest.mark.parametrize(
        ("resolution", "quality", "qualities", "tokens"),
        [
            ("1K", "low", ("low", "medium", "high"), 138),
            ("2K", "low", ("low", "medium", "high"), 205),
            ("1K", None, ("low", "medium", "high"), 1234),
            ("1K", "low", (), 1234),
        ],
    )
    async def test_batch_estimate_uses_the_effective_quality(
        self, db_factory, monkeypatch, resolution, quality, qualities, tokens
    ):
        from server.services.admission.cost_estimation import estimate_image_batch_cost

        self._install(monkeypatch, qualities=qualities)
        settings: dict[str, str] = {"resolution": resolution}
        if quality is not None:
            settings["quality"] = quality
        project = {
            "title": "T",
            "content_mode": "narration",
            "image_provider_t2i": "openai/gpt-image-2",
            "model_settings": {"openai/gpt-image-2": settings},
        }

        estimated = await estimate_image_batch_cost(
            project, ["t2i"], aspect_ratio="9:16", resolver=ConfigResolver(db_factory), session_factory=db_factory
        )

        assert estimated.total == {"USD": pytest.approx(self._usd(tokens))}
        assert estimated.unpriced_count == 0

    @pytest.mark.parametrize("endpoint", ["openai-images", "openrouter-images"])
    async def test_custom_provider_estimate_follows_the_endpoint_channel_fact(self, db_factory, monkeypatch, endpoint):
        """自定义供应商按模型行的端点求有效画质可选值：OpenAI Images 端点按存值估，OpenRouter 端点忽略存值。"""
        from lib.db.repositories.custom_provider_repo import CustomProviderRepository
        from server.services.admission.cost_estimation import estimate_image_batch_cost

        self._install(monkeypatch, qualities=("low", "medium", "high"))
        async with db_factory() as session:
            await CustomProviderRepository(session).create_provider(
                display_name="Relay",
                discovery_format="openai",
                base_url="https://api.example.com",
                api_key="k",
                models=[{"model_id": "gpt-image-2", "display_name": "GPT Image 2", "endpoint": endpoint}],
            )
            await session.commit()

        async def _estimate(settings: dict[str, str]):
            project = {
                "title": "T",
                "content_mode": "narration",
                "image_provider_t2i": "custom-1/gpt-image-2",
                "model_settings": {"custom-1/gpt-image-2": settings},
            }
            return await estimate_image_batch_cost(
                project, ["t2i"], aspect_ratio="9:16", resolver=ConfigResolver(db_factory), session_factory=db_factory
            )

        selected = await _estimate({"resolution": "1K", "quality": "low"})
        unselected = await _estimate({"resolution": "1K"})
        if endpoint == "openai-images":
            assert selected.total == {"USD": pytest.approx(self._usd(138))}
            assert unselected.total == {"USD": pytest.approx(self._usd(1234))}
        else:
            assert (selected.total, selected.unpriced_count) == (unselected.total, unselected.unpriced_count)

    async def test_case_differing_quality_is_sent_but_has_no_output_estimate(self, db_factory, monkeypatch):
        from server.services.admission.cost_estimation import estimate_image_batch_cost

        self._install(monkeypatch, qualities=("low", "medium", "high"))
        project = {
            "title": "T",
            "content_mode": "narration",
            "image_provider_t2i": "openai/gpt-image-2",
            "model_settings": {"openai/gpt-image-2": {"resolution": "1K", "quality": "LOW"}},
        }

        estimated = await estimate_image_batch_cost(
            project, ["t2i"], aspect_ratio="9:16", resolver=ConfigResolver(db_factory), session_factory=db_factory
        )

        assert (estimated.total, estimated.unpriced_count) == ({}, 1)

    @pytest.mark.parametrize("grid", [False, True])
    async def test_storyboard_and_grid_estimates_use_the_effective_quality(self, db_factory, monkeypatch, grid):
        self._install(monkeypatch, qualities=("low", "medium", "high"))
        seg_ids = [f"E1S{i:03d}" for i in range(1, 10)]
        scripts = {"ep1.json": _make_script(1, seg_ids, [6] * 9)}

        async def _episode_image_usd(settings: dict[str, str]) -> float:
            project_data = {
                "title": "Test",
                "content_mode": "narration",
                "generation_mode": "storyboard",
                "grid_storyboard": grid,
                "image_provider_t2i": "openai/gpt-image-2",
                "model_settings": {"openai/gpt-image-2": settings},
                "episodes": [{"episode": 1, "title": "Ep1", "script_file": "ep1.json"}],
            }
            service = CostEstimationService(ConfigResolver(db_factory), db_factory)
            result = await service.compute(project_data, scripts, project_name="proj")
            return result["episodes"][0]["totals"]["estimate"]["image"]["USD"]

        images = 1 if grid else 9
        assert await _episode_image_usd({"resolution": "1K", "quality": "low"}) == pytest.approx(
            images * self._usd(138), abs=1e-5
        )
        assert await _episode_image_usd({"resolution": "2K", "quality": "low"}) == pytest.approx(
            images * self._usd(205), abs=1e-5
        )
        assert await _episode_image_usd({"resolution": "1K"}) == pytest.approx(images * self._usd(1234), abs=1e-5)
