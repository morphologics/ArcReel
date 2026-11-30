"""Audio switch pre-check on the Agent video enqueue path.

Configurations the WebUI submit entry rejects (a model whose final cut always has sound + audio turned off) must
also be rejected when enqueued from the Agent -- letting them through would make the orchestration layer drop all
voice constraints on the silent path, and the user gets a final cut with sound but without voice constraints.
Storyboard mode reuses ``server.services.tasks.video_caps``; reference-to-video carries the same criterion in the
shared request projection.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lib.config.resolver import ConfigResolver
from lib.config.service import ConfigService
from lib.generation.generation_queue_client import TaskSpec
from lib.generation.generation_result import GenerationSelectionMode
from lib.i18n import SUPPORTED_LOCALES, _, render_message
from lib.project.project_schema import CURRENT_PROJECT_SCHEMA_VERSION
from lib.script.reference_video.request_projection import ReferenceRequestOptions
from lib.script.reference_video.text_parser import extract_mentions
from server.services.admission import video_batch_admission as admission_mod
from server.services.admission.video_batch_admission import admit_reference_video_batch
from server.services.tasks.video_caps import AudioSwitchConflict, assert_audio_switch_supported
from server.tool_runtime import ToolOutcome
from tests.factories import make_display_names, make_video_request_facts
from tests.fakes import bind_session_factory, use_active_tasks_lookup, use_reference_projection
from tests.integration.server.agent_tool_support import (
    ToolHarness,
    read_generation_result,
    run_generate_videos,
)

_ALWAYS_AUDIBLE = "dashscope/wan2.7-i2v"
_CONTROLLABLE = "ark/doubao-seedance-2-0-260128"


_EPISODE_1 = {"scope": "episode", "episode_id": 1}


def _admission_codes(out: ToolOutcome[Any]) -> dict[str, list[str]]:
    assert isinstance(out.value, dict)
    return {
        unit["unit_id"]: [problem["code"] for problem in unit["problems"]]
        for unit in out.value["batch_admission"]["units"]
    }


async def _seed_settings(factory: async_sessionmaker[AsyncSession], **settings: str) -> None:
    """Write system settings into the shared DB fixture's database."""
    async with factory() as session:
        svc = ConfigService(session)
        for key, value in settings.items():
            await svc.set_setting(key, value)
        await session.commit()


def _unit_spec(unit: dict[str, Any]) -> TaskSpec:
    """Stand-in spec for an enqueueable unit: only used to make the per-bucket dedup decide "this one gets enqueued"."""
    return TaskSpec.from_request(
        task_type="video",
        media_type="video",
        resource_id=str(unit["unit_id"]),
        prompt="镜头",
        script_file="episode_1.json",
    )


class TestAssertAudioSwitchSupported:
    async def test_always_audible_model_with_audio_off_names_provider_and_model(self, db_factory, monkeypatch):
        await _seed_settings(db_factory, default_video_backend=_ALWAYS_AUDIBLE, video_generate_audio="false")
        bind_session_factory(monkeypatch, db_factory)

        with pytest.raises(ValueError, match=r"always has sound, so audio cannot be turned off") as exc_info:
            await assert_audio_switch_supported({}, "i2v")

        assert "dashscope/wan2.7-i2v" in str(exc_info.value)

    async def test_controllable_model_keeps_the_off_setting(self, db_factory, monkeypatch):
        await _seed_settings(db_factory, default_video_backend=_CONTROLLABLE, video_generate_audio="false")
        bind_session_factory(monkeypatch, db_factory)

        await assert_audio_switch_supported({}, "i2v")

        # After the gate lets it through, the audio-off setting takes effect unchanged and is not rewritten to sound-on
        assert await ConfigResolver(db_factory).video_generate_audio_for_project({}) is False


class TestStoryboardRouteGate:
    """Storyboard mode: the gate is independent of content mode, but only blocks when there really are tasks to enqueue."""

    async def test_gate_is_content_mode_agnostic(self, tmp_path, monkeypatch):
        seen: list[str] = []

        async def _reject(_project, generation_type, **_kwargs):
            seen.append(generation_type)
            raise AudioSwitchConflict("dashscope", "wan2.7-i2v")

        monkeypatch.setattr(admission_mod, "assert_audio_switch_supported", _reject)
        conflict = await admission_mod.audio_switch_conflict({"generation_mode": "storyboard"})
        assert conflict is not None
        assert conflict.code == "video_audio_switch_not_supported"
        assert seen == ["i2v"]

    async def test_voice_characters_resolve_independently_of_the_gate(self, tmp_path, monkeypatch):
        async def _not_silent(_project):
            return False

        monkeypatch.setattr(admission_mod, "resolve_project_is_silent", _not_silent)
        project = {"generation_mode": "storyboard", "characters": {"张三": {"description": "主角"}}}
        assert await admission_mod.resolve_voice_context(project, "drama") == project["characters"]


class TestReferenceRouteGate:
    """Reference-to-video: call the shared request projection for the units actually being enqueued in this batch."""

    @staticmethod
    def _stub_current_state(monkeypatch) -> None:
        async def _no_active(**_kwargs):
            return []

        use_active_tasks_lookup(monkeypatch, _no_active)

    async def test_projects_each_pending_unit_and_skips_done_units(self, tmp_path, monkeypatch):
        seen: list[str] = []

        class _Projection:
            unit_id = "test"
            blocking_problems: tuple[object, ...] = ()
            cost = None
            planned_duration = 8
            request_duration = None

            def to_advisory_payload(self):
                return {"allowed": True, "unit_id": "test", "problems": []}

        async def _record(*, unit, **_kwargs):
            # The stand-in only needs to produce predictable bucketing signals: this case's project is empty, so unregistered
            # names would all be filtered out by production's unit_reference_declarations; hence judge directly by mentions in the
            # body text.
            seen.append("r2v" if extract_mentions(str(unit.get("text") or "")) else "i2v")
            return _Projection()

        self._stub_current_state(monkeypatch)
        use_reference_projection(monkeypatch, _record)
        units = [
            {"unit_id": "E1U1", "text": "@[张三] 推门"},
            {"unit_id": "E1U2", "text": "@[李四] 举杯"},
            {"unit_id": "E1U3", "text": "空镜：长街"},
        ]
        await admit_reference_video_batch(
            project_name="demo",
            project={},
            project_path=tmp_path,
            script={"video_units": units},
            script_file="episode_1.json",
            units=units,
            request_options=ReferenceRequestOptions(),
            operation="generate_video",
            selection=GenerationSelectionMode.MISSING_ONLY,
            spec_check=_unit_spec,
        )
        assert seen == ["r2v", "r2v", "i2v"]

    async def test_units_that_cannot_be_enqueued_do_not_trigger_projection(self, tmp_path, monkeypatch):
        """Units that cannot be enqueued must not trigger resolution: they would never be generated; the decision stops at
        the earlier rejection.
        """
        called = False

        async def _record(**_kwargs):
            nonlocal called
            called = True

        def _reject(_unit):
            raise ValueError("正文为空")

        self._stub_current_state(monkeypatch)
        use_reference_projection(monkeypatch, _record)
        admission = await admit_reference_video_batch(
            project_name="demo",
            project={},
            project_path=tmp_path,
            script={"video_units": []},
            script_file="episode_1.json",
            units=[{"unit_id": "E1U1", "text": ""}],
            request_options=ReferenceRequestOptions(),
            operation="generate_video",
            selection=GenerationSelectionMode.MISSING_ONLY,
            spec_check=_reject,
        )
        assert called is False
        assert not admission.admitted


class _EpisodePM:
    """A pm stand-in sufficient for the episode tool: one segment per episode; whether storyboard images exist is up to
    the caller.

    The project is built in production shape: current schema, script bound in the episodes ledger, persisted
    storyboard images registered via manifest activation at construction -- the manifest is the single source for
    reading generated artifacts. After construction, cases stuff malformed entries into the in-memory script or
    rewrite prompts to verify per-entry rejection on the tool side; those changes are not written back to disk, so
    the manifest keeps this clean baseline.
    """

    def __init__(self, project_dir: Path, *, with_storyboard: bool) -> None:
        self._project_dir = project_dir
        item: dict[str, Any] = {
            "segment_id": "E1S01",
            "novel_text": "镜头缓缓扫过原野。",
            "image_prompt": "原野远景",
            "video_prompt": "镜头平移",
        }
        if with_storyboard:
            item["generated_assets"] = {"storyboard_image": "storyboards/scene_E1S01.png"}
        self.script_payload: dict[str, Any] = {"content_mode": "narration", "episode": 1, "segments": [item]}
        self.project_payload: dict[str, Any] = {
            "schema_version": CURRENT_PROJECT_SCHEMA_VERSION,
            "content_mode": "narration",
            "generation_mode": "storyboard",
            "episodes": [{"episode": 1, "script_file": "scripts/episode_1.json"}],
        }
        self._mirror()

    def get_project_path(self, _name: str) -> Path:
        return self._project_dir

    def _mirror(self) -> None:
        """Persist the baseline project and activate the artifact manifest, equivalent to production's migration backfill."""

        from lib.artifacts.artifact_activation import activate_artifact_target_state

        self._project_dir.mkdir(parents=True, exist_ok=True)
        (self._project_dir / "project.json").write_text(
            json.dumps(self.project_payload, ensure_ascii=False), encoding="utf-8"
        )
        scripts_dir = self._project_dir / "scripts"
        scripts_dir.mkdir(exist_ok=True)
        (scripts_dir / "episode_1.json").write_text(
            json.dumps(self.script_payload, ensure_ascii=False), encoding="utf-8"
        )
        activate_artifact_target_state(self._project_dir, bump_schema=False)

    def load_project(self, _name: str) -> dict[str, Any]:
        return self.project_payload

    def load_script(self, _name: str, _filename: str) -> dict[str, Any]:
        return self.script_payload


class TestStoryboardGateSkipsEmptyBatches:
    """When there are no tasks to enqueue the gate is not triggered: an existing audio-off configuration must not turn a
    no-op into an error.
    """

    async def test_all_items_filtered_out_still_fails_without_consulting_the_gate(self, tmp_path, monkeypatch):
        """When all entries lack storyboard images, the report should be per-ID input unavailable, not an audio switch
        conflict.
        """
        project_dir = tmp_path / "demo"
        (project_dir / "storyboards").mkdir(parents=True)
        (project_dir / "storyboards" / "scene_E1S01.png").write_bytes(b"")
        ctx = ToolHarness(project_name="demo", data_root=tmp_path, pm=_EpisodePM(project_dir, with_storyboard=False))
        rejected: list[str] = []

        async def _reject(_project, generation_type, **_kwargs):
            rejected.append(generation_type)
            raise ValueError("成片恒有声")

        monkeypatch.setattr(admission_mod, "assert_audio_switch_supported", _reject)
        enqueue = AsyncMock(return_value=([], []))

        out = await run_generate_videos(ctx, _EPISODE_1, batch_waiter=enqueue)

        assert rejected == []
        result = read_generation_result(out)
        assert result.blocked == ["E1S01"]
        assert [item.problem.code for item in result.items if item.problem is not None] == [
            "generation_unit_input_unusable"
        ]


class TestStoryboardGateEntersAdmission:
    """Audio switch conflicts are reported in full together with other gaps before tasks are created, not left until
    after confirmation.
    """

    @pytest.fixture(autouse=True)
    def _no_active_tasks(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Admission checks active tasks: unit tests do not touch the real database; always answer "no active tasks"."""

        async def _none(**_kwargs):
            return []

        use_active_tasks_lookup(monkeypatch, _none)

    def _ctx(self, tmp_path: Path) -> ToolHarness:
        project_dir = tmp_path / "demo"
        (project_dir / "storyboards").mkdir(parents=True)
        (project_dir / "storyboards" / "scene_E1S01.png").write_bytes(b"")
        return ToolHarness(
            project_name="demo",
            data_root=tmp_path,
            pm=_EpisodePM(project_dir, with_storyboard=True),
        )

    async def test_audio_switch_conflict_is_reported_as_a_blocked_admission(
        self, tmp_path, set_admission_video_request_facts
    ):
        enqueue = AsyncMock(return_value=([], []))
        set_admission_video_request_facts(make_video_request_facts(requested_generate_audio=False))

        out = await run_generate_videos(self._ctx(tmp_path), _EPISODE_1, batch_waiter=enqueue)

        assert out.value["batch_admission"]["decision"] == "blocked"
        enqueue.assert_not_awaited()
        assert _admission_codes(out) == {"E1S01": ["video_audio_switch_not_supported"]}

    async def test_audio_switch_conflict_renders_with_display_names(self, tmp_path, set_admission_video_request_facts):
        """The conflict problem carries the actual provider and model: the UI renders them as names from the catalog,
        exposing no placeholders or internal IDs.
        """
        set_admission_video_request_facts(
            make_video_request_facts(provider_id="custom-7", model_id="shared-model", requested_generate_audio=False)
        )

        out = await run_generate_videos(self._ctx(tmp_path), _EPISODE_1, batch_waiter=AsyncMock(return_value=([], [])))

        assert isinstance(out.value, dict)
        (problem,) = [
            problem
            for unit in out.value["batch_admission"]["units"]
            for problem in unit["problems"]
            if problem["code"] == "video_audio_switch_not_supported"
        ]
        # The same upstream model ID has a different name under another provider: only with the provider can this one
        # model name be found
        models = {("custom-7", "shared-model"): "甲网关模型", ("custom-8", "shared-model"): "乙网关模型"}
        for locale in SUPPORTED_LOCALES:
            names = make_display_names(locale, providers={"custom-7": "我的网关"}, models=models)
            rendered = render_message(
                problem["code"],
                problem["params"],
                lambda key, locale=locale, **params: _(key, locale=locale, **params),
                names,
            )
            assert "{" not in rendered
            assert "custom-7" not in rendered
            assert "shared-model" not in rendered
            assert "我的网关" in rendered
            assert "甲网关模型" in rendered

    async def test_a_blank_prompt_is_refused_per_unit(self, tmp_path, monkeypatch):
        """A blank prompt cannot build a TaskSpec: that entry enters the verdict with its own problem code instead of
        turning the whole batch into a generic error.
        """

        async def _allow(_project, _generation_type, **_kwargs):
            return None

        enqueue = AsyncMock(return_value=([], []))
        monkeypatch.setattr(admission_mod, "assert_audio_switch_supported", _allow)
        ctx = self._ctx(tmp_path)
        ctx.pm.script_payload["segments"][0]["video_prompt"] = "   "

        out = await run_generate_videos(ctx, _EPISODE_1, batch_waiter=enqueue)

        enqueue.assert_not_awaited()
        assert out.value["batch_admission"]["decision"] == "blocked"
        assert _admission_codes(out) == {"E1S01": ["generation_unit_request_invalid"]}

    async def test_the_audio_conflict_joins_the_other_problems_of_the_same_unit(
        self, tmp_path, set_admission_video_request_facts
    ):
        """The audio conflict and other gaps of the same unit go on the same ticket: the user sees everything at once instead
        of fixing one and hitting the next.
        """
        enqueue = AsyncMock(return_value=([], []))
        set_admission_video_request_facts(make_video_request_facts(requested_generate_audio=False))
        ctx = self._ctx(tmp_path)
        ctx.pm.script_payload["segments"][0]["characters_in_segment"] = ["无名氏"]

        out = await run_generate_videos(ctx, _EPISODE_1, batch_waiter=enqueue)

        enqueue.assert_not_awaited()
        assert _admission_codes(out) == {"E1S01": ["reference_asset_unregistered", "video_audio_switch_not_supported"]}
