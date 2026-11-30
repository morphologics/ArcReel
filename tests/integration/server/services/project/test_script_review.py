"""Service-layer and pure-logic tests for script_plan->prompt_authoring content review.

Only externally observable behavior is tested: content review state transitions (script_plan produced ->
pending -> blocked -> confirm -> confirmed -> released), scope, waiting for review again after content edits,
and structural validation.
"""

from __future__ import annotations

import asyncio
import json
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

import portalocker
import pytest

from lib.artifacts.artifact_activation import activate_artifact_target_state
from lib.artifacts.artifact_manifest import ArtifactKey, ArtifactManifestEntry, ProjectArtifactManifestAdapter
from lib.artifacts.version_manager import VersionManager
from lib.config.resolver import ConfigResolver
from lib.generation.video_request_facts import VideoRequestFactsFailure
from lib.i18n import _ as i18n_message
from lib.infra.json_io import atomic_write_json
from lib.project import project_trash
from lib.project.project_activity import ACTIVITY_FILENAME, record_project_activity, recorded_project_activity
from lib.project.project_manager import ProjectManager, find_episode
from lib.project.project_schema import CURRENT_PROJECT_SCHEMA_VERSION
from lib.project.resource_paths import resource_relative_path
from lib.script import script_review
from server.agent_toolset.script_authoring import CONFIRM_SCRIPT_REVIEW, GENERATE_EPISODE_SCRIPT
from server.services.project.script_review import ScriptReviewError, ScriptReviewService
from server.tool_runtime import TextGenerationResult
from tests.factories import make_video_request_facts, register_project_sources
from tests.fakes import FakeConfigResolver, use_artifact_registration
from tests.integration.server.agent_tool_support import ToolHarness, run_declared_tool


def _drama_script_plan() -> dict:
    return {
        "title": "第一集",
        "scenes": [
            {
                "scene_id": "E1S01",
                "duration_seconds": 8,
                "segment_break": False,
                "characters_in_scene": ["阿离"],
                "scenes": [],
                "props": [],
                "scene_description": "雨夜，阿离立于屋檐下",
                "utterances": [
                    {"kind": "voiceover", "speaker": None, "text": "三年后。"},
                    {"kind": "dialogue", "speaker": "阿离", "text": "你终于回来了。"},
                ],
                "source_text": "三年后，阿离立于屋檐下，轻声道：你终于回来了。",
            }
        ],
    }


def _admitted_drama_script_plan() -> dict:
    """Confirming converts, and the conversion passes speech admission: shots keep only dialogue lines, not mixed
    with voiceover.
    """
    plan = _drama_script_plan()
    plan["scenes"][0]["utterances"] = [{"kind": "dialogue", "speaker": "阿离", "text": "你终于回来了。"}]
    return plan


def _narration_script_plan() -> dict:
    return {
        "episode": 1,
        "segments": [
            {
                "segment_id": "E1S01",
                "novel_text": "裴与出征后的第二年，送回一个襁褓中的婴儿。",
                "duration_seconds": 6,
                "segment_break": False,
                "characters_in_segment": ["裴与"],
                "scenes": [],
                "props": [],
            }
        ],
    }


def _rv_script_plan() -> dict:
    """Structured intermediate state of a reference_video script_plan (``script_plan_reference_units.json`` shape).

    The body text is the unit's single source of truth: reference images are derived from its ``@[name]`` at read
    time and not written to disk.
    """
    return {
        "units": [
            {
                "unit_id": "E1U01",
                "text": "@[阿离] 立于屋檐下，望向雨幕。\n@[裴与] 策马自远方而来。",
                "duration_seconds": 8,
                "source_text": "阿离立在檐下看雨，裴与骑马远远而来。",
            }
        ],
    }


def _narrowed_rv_facts(supported_durations):
    """Effective duration options are 4/8 s, covering config narrowing and declared-set narrowing after a model
    switch.
    """
    return make_video_request_facts(
        route="reference_video",
        generation_type="i2v",
        supported_durations=supported_durations,
        allowed_durations=(4, 8),
    )


def _off_tier_rv_script_plan() -> dict:
    """The second unit's confirmed duration of 6 s falls outside the narrowed duration options."""
    plan = _rv_script_plan()
    plan["units"][0]["duration_seconds"] = 4
    plan["units"].append({"unit_id": "E1U02", "text": "@[裴与] 策马而来。", "duration_seconds": 6})
    return plan


@pytest.fixture(autouse=True)
def unresolvable_video_request_facts(set_video_request_facts) -> None:
    """By default this module makes video request facts resolve no model: no DB access, and the system default
    model's tiers do not drift into assertions.

    Cases that need specific tiers use the ``video_request_facts`` fixture or call ``set_video_request_facts``
    again to override.
    """
    set_video_request_facts(VideoRequestFactsFailure("video_capability_unavailable", (("capability", "i2v"),)))


def _make_project(
    tmp_path: Path,
    content_mode: str,
    *,
    generation_mode: str | None = None,
) -> ProjectManager:
    """Build a test project; tiers are determined by the video request facts supplied by the case via
    ``set_video_request_facts``.
    """
    pm = ProjectManager(tmp_path / "projects")
    pm.create_project("demo")
    pm.create_project_metadata("demo", "Demo", "Anime", content_mode)
    pm.add_character("demo", "阿离", "少女")
    pm.add_character("demo", "裴与", "将军")
    pm.add_episode("demo", 1, "第一集", "scripts/episode_1.json")
    if generation_mode is not None:

        def _set_mode(p: dict) -> None:
            p["generation_mode"] = generation_mode

        pm.update_project("demo", _set_mode)
    return pm


def _service(pm: ProjectManager) -> ScriptReviewService:
    """Tier assertions of the content review panel and of the confirm conversion both read video request facts,
    which the case supplies; the injected resolver is only a placeholder.
    """
    return ScriptReviewService(pm, config_resolver=cast(ConfigResolver, FakeConfigResolver()))


def _register_script_plan(pm: ProjectManager) -> None:
    """The conversion reads the registered final script plan: add the source and activate the artifact manifest so
    the plan artifact is provable and registered.
    """
    project_path = pm.get_project_path("demo")
    source = project_path / "source" / "episode_1.txt"
    if not source.exists():
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text("三年后，阿离立于屋檐下：你终于回来了。", encoding="utf-8")
    activate_artifact_target_state(project_path, bump_schema=False)


def _write_script_plan(pm: ProjectManager, content_mode: str, content: dict) -> Path:
    filename = "script_plan_normalized_script.json" if content_mode == "drama" else "script_plan_segments.json"
    drafts = pm.get_project_path("demo") / "drafts" / "episode_1"
    drafts.mkdir(parents=True, exist_ok=True)
    path = drafts / filename
    atomic_write_json(path, content)
    _register_script_plan(pm)
    return path


def _write_rv_script_plan(pm: ProjectManager, content: dict) -> Path:
    """Write the structured script_plan for reference_video (``script_plan_reference_units.json``)."""
    drafts = pm.get_project_path("demo") / "drafts" / "episode_1"
    drafts.mkdir(parents=True, exist_ok=True)
    path = drafts / "script_plan_reference_units.json"
    atomic_write_json(path, content)
    _register_script_plan(pm)
    return path


def test_content_fingerprint_of_data_matches_path_based_fingerprint(tmp_path: Path):
    """For the same content, the fingerprint taken from the parsed object must equal the one taken from the file
    path - both share the same normalization logic, so callers can safely use the former instead of a second
    disk read "re-checking the path after loading into memory".
    """
    path = tmp_path / "content.json"
    data = {"b": 2, "a": 1, "nested": {"z": [3, 2, 1]}}
    atomic_write_json(path, data)

    assert script_review.content_fingerprint_of_data(data) == script_review.content_fingerprint(path)


def _write_prompt_authoring(pm: ProjectManager) -> Path:
    """Write the prompt_authoring artifact (the generated script JSON), simulating "prompt_authoring already produced"."""
    scripts = pm.get_project_path("demo") / "scripts"
    scripts.mkdir(parents=True, exist_ok=True)
    path = scripts / "episode_1.json"
    atomic_write_json(path, {"title": "第一集", "scenes": []})
    return path


def _make_manual_split_project(tmp_path: Path, content_mode: str) -> ProjectManager:
    """Project without a whole source and with an empty ledger: episodes are built by the caller registering each
    one or writing files directly.
    """
    pm = ProjectManager(tmp_path / "projects")
    pm.create_project("demo")
    pm.create_project_metadata("demo", "Demo", "Anime", content_mode)
    return pm


def _write_source_text(pm: ProjectManager, filename: str, text: str) -> Path:
    source_dir = pm.get_project_path("demo") / "source"
    source_dir.mkdir(parents=True, exist_ok=True)
    path = source_dir / filename
    path.write_text(text, encoding="utf-8")
    return path


def _set_episode_target_duration(pm: ProjectManager, seconds: int) -> None:
    def _set(project: dict) -> None:
        project["episode_target_duration"] = seconds

    pm.update_project("demo", _set)


class TestEpisodeTargetDuration:
    """The review panel's "episode total / target" comparison comes from state: target and total come from the
    same read.
    """

    async def test_state_carries_the_project_target(self, tmp_path):
        pm = _make_project(tmp_path, "drama")
        _set_episode_target_duration(pm, 90)
        _write_script_plan(pm, "drama", _drama_script_plan())

        state = await _service(pm).get_state("demo", 1)

        assert state["episode_target_duration"] == 90

    async def test_state_reports_no_target_when_unset(self, tmp_path):
        pm = _make_project(tmp_path, "drama")
        _write_script_plan(pm, "drama", _drama_script_plan())

        state = await _service(pm).get_state("demo", 1)

        assert state["episode_target_duration"] is None

    async def test_out_of_range_value_degrades_to_no_target(self, tmp_path):
        """Dirty values from hand-editing project.json should not make the panel compare against an out-of-range target."""
        pm = _make_project(tmp_path, "drama")
        _set_episode_target_duration(pm, 5)
        _write_script_plan(pm, "drama", _drama_script_plan())

        state = await _service(pm).get_state("demo", 1)

        assert state["episode_target_duration"] is None


def _narration_script(*segments: dict, metadata: dict | None = None) -> dict:
    script: dict = {"episode": 1, "title": "第一集", "content_mode": "narration", "segments": list(segments)}
    if metadata is not None:
        script["metadata"] = metadata
    return script


def _narration_script_segment(segment_id: str, **overrides: object) -> dict:
    segment: dict = {
        "segment_id": segment_id,
        "duration_seconds": 6,
        "novel_text": "原文",
        "characters_in_segment": [],
        "scenes": [],
        "props": [],
        "image_prompt": "画面",
        "video_prompt": "动作",
        "generated_assets": {},
    }
    segment.update(overrides)
    return segment


def _write_script(pm: ProjectManager, script: dict) -> None:
    atomic_write_json(pm.get_project_path("demo") / "scripts" / "episode_1.json", script)


class TestDramaGateFlow:
    async def test_no_script_plan_then_pending_then_confirmed(self, tmp_path, video_request_facts):
        pm = _make_project(tmp_path, "drama")
        svc = _service(pm)

        # script_plan not produced
        assert (await svc.get_state("demo", 1))["status"] == "no_script_plan"

        # script_plan produced -> reviewable intermediate state, blocked
        _write_script_plan(pm, "drama", _admitted_drama_script_plan())
        state = await svc.get_state("demo", 1)
        assert state["status"] == "pending_review"
        assert state["content"]["scenes"][0]["scene_id"] == "E1S01"
        assert state["content"]["scenes"][0]["utterances"][0]["speaker"] == "阿离"
        project_path = pm.get_project_path("demo")
        project = pm.load_project("demo")
        assert script_review.review_status(project_path, project, 1) == "pending_review"

        # Confirm -> released
        confirmed = await svc.confirm("demo", 1)
        assert confirmed["status"] == "confirmed"
        assert confirmed["confirmed_at"]
        project = pm.load_project("demo")
        assert script_review.review_status(project_path, project, 1) == "confirmed"

    async def test_saving_confirmed_script_plan_is_rejected_without_writing(self, tmp_path, video_request_facts):
        pm = _make_project(tmp_path, "drama")
        svc = _service(pm)
        path = _write_script_plan(pm, "drama", _admitted_drama_script_plan())
        await svc.confirm("demo", 1)
        before = path.read_bytes()

        edited = _admitted_drama_script_plan()
        edited["scenes"][0]["scene_description"] = "雨势渐急，阿离仍站在屋檐下"
        with pytest.raises(ScriptReviewError) as exc:
            await svc.save_content("demo", 1, edited)

        assert exc.value.code == "script_plan_confirmed"
        assert path.read_bytes() == before
        assert (await svc.get_state("demo", 1))["status"] == "confirmed"

    async def test_rerun_script_plan_after_confirm_repends_and_reopens_editing(self, tmp_path, video_request_facts):
        pm = _make_project(tmp_path, "drama")
        svc = _service(pm)
        _write_script_plan(pm, "drama", _admitted_drama_script_plan())
        await svc.confirm("demo", 1)

        rerun = _admitted_drama_script_plan()
        rerun["scenes"][0]["scene_description"] = "雨势渐急，阿离仍站在屋檐下"
        _write_script_plan(pm, "drama", rerun)
        assert (await svc.get_state("demo", 1))["status"] == "pending_review"

        edited = _admitted_drama_script_plan()
        edited["scenes"][0]["scene_description"] = "雨停了"
        state = await svc.save_content("demo", 1, edited)
        assert state["status"] == "pending_review"
        assert state["content"]["scenes"][0]["scene_description"] == "雨停了"

    async def test_legacy_mixed_scene_allows_metadata_edit_but_rejects_speech_edit_atomically(self, tmp_path):
        pm = _make_project(tmp_path, "drama")
        svc = _service(pm)
        path = _write_script_plan(pm, "drama", _drama_script_plan())

        metadata_edit = _drama_script_plan()
        metadata_edit["scenes"][0]["scene_description"] = "雨势渐急，阿离仍站在屋檐下"
        await svc.save_content("demo", 1, metadata_edit)

        speech_edit = json.loads(json.dumps(metadata_edit, ensure_ascii=False))
        speech_edit["scenes"][0]["utterances"][1]["text"] = "别过来。"
        with pytest.raises(ScriptReviewError) as exc_info:
            await svc.save_content("demo", 1, speech_edit)

        assert exc_info.value.code == "speech_admission"
        assert exc_info.value.admission is not None
        assert exc_info.value.admission.problems[0].code == "mixed_speech"
        assert json.loads(path.read_text(encoding="utf-8")) == metadata_edit

    async def test_repairing_marked_drama_candidate_clears_replan_marker(self, tmp_path):
        pm = _make_project(tmp_path, "drama")
        svc = _service(pm)
        candidate = _drama_script_plan()
        candidate["scenes"][0]["needs_replan"] = True
        path = _write_script_plan(pm, "drama", candidate)

        repaired = json.loads(json.dumps(candidate, ensure_ascii=False))
        repaired["scenes"][0]["utterances"] = [{"kind": "dialogue", "speaker": "阿离", "text": "你终于回来了。"}]
        await svc.save_content("demo", 1, repaired)

        saved = json.loads(path.read_text(encoding="utf-8"))
        assert "needs_replan" not in saved["scenes"][0]

    async def test_metadata_edit_cannot_clear_drama_replan_marker(self, tmp_path):
        pm = _make_project(tmp_path, "drama")
        svc = _service(pm)
        candidate = _drama_script_plan()
        candidate["scenes"][0]["needs_replan"] = True
        path = _write_script_plan(pm, "drama", candidate)

        metadata_edit = json.loads(json.dumps(candidate, ensure_ascii=False))
        metadata_edit["scenes"][0].pop("needs_replan")
        metadata_edit["scenes"][0]["scene_description"] = "雨势渐急，阿离仍站在屋檐下"
        await svc.save_content("demo", 1, metadata_edit)

        saved = json.loads(path.read_text(encoding="utf-8"))
        assert saved["scenes"][0]["needs_replan"] is True
        with pytest.raises(ScriptReviewError) as exc:
            await svc.confirm("demo", 1)
        assert exc.value.code == "speech_admission"
        assert exc.value.admission is not None
        assert exc.value.admission.problems[0].code == "needs_replan"

    async def test_whitespace_reformat_keeps_confirmed(self, tmp_path, video_request_facts):
        """Pure key-order / whitespace reformatting does not change semantics -> fingerprint unchanged, stays confirmed."""
        pm = _make_project(tmp_path, "drama")
        svc = _service(pm)
        path = _write_script_plan(pm, "drama", _admitted_drama_script_plan())
        await svc.confirm("demo", 1)

        # Rewrite the same content with different indentation / key order
        path.write_text(json.dumps(_admitted_drama_script_plan(), ensure_ascii=False, indent=4), encoding="utf-8")
        assert (await svc.get_state("demo", 1))["status"] == "confirmed"


async def _confirm_over_existing_script(pm: ProjectManager) -> dict:
    """When the episode already has a final script, acknowledge the overwrite by the overwrite listing's version
    and confirm.
    """
    svc = _service(pm)
    revision = (await svc.get_state("demo", 1))["script_overwrite"]["revision"]
    return await svc.confirm("demo", 1, overwrite_revision=revision)


def _formal_script(pm: ProjectManager) -> dict:
    return json.loads((pm.get_project_path("demo") / "scripts" / "episode_1.json").read_text(encoding="utf-8"))


def _entry_claims(entry_id: str) -> dict[ArtifactKey, ArtifactManifestEntry]:
    digest = f"sha256-v1:{'a' * 64}"
    return {
        ArtifactKey.episode_storyboard(1, entry_id): ArtifactManifestEntry(
            artifact_path=f"storyboards/scene_{entry_id}.png", basis_digest=digest
        ),
        ArtifactKey.episode_video(1, entry_id): ArtifactManifestEntry(
            artifact_path=f"videos/scene_{entry_id}.mp4", basis_digest=digest
        ),
    }


class TestConfirmMaterializesScript:
    @pytest.mark.parametrize("existing_script", [False, True], ids=["create", "overwrite"])
    async def test_rename_in_progress_rewrites_concurrently_confirmed_script(
        self, tmp_path, video_request_facts, monkeypatch, existing_script
    ):
        pm = _make_project(tmp_path, "narration")
        plan = _write_script_plan(pm, "narration", _narration_script_plan())
        if existing_script:
            _write_script(pm, _narration_script(_narration_script_segment("E1S01")))

        plan_lock = plan.parent / f".{plan.name}.lock"
        rename_at_plan = threading.Event()
        confirmation_finished = threading.Event()
        real_enter = portalocker.Lock.__enter__

        def synchronize_plan_lock(lock: portalocker.Lock):
            if Path(lock.filename) == plan_lock and not rename_at_plan.is_set():
                rename_at_plan.set()
                assert confirmation_finished.wait(5), "确认在改名等待规划锁时被阻塞"
            return real_enter(lock)

        monkeypatch.setattr(portalocker.Lock, "__enter__", synchronize_plan_lock)
        rename = asyncio.create_task(asyncio.to_thread(pm.rename_asset, "demo", "characters", "裴与", "裴将军"))
        try:
            assert await asyncio.to_thread(rename_at_plan.wait, 5)
            if existing_script:
                await _confirm_over_existing_script(pm)
            else:
                await _service(pm).confirm("demo", 1)
        finally:
            confirmation_finished.set()
            await rename

        project = pm.load_project("demo")
        assert "裴将军" in project["characters"]
        assert "裴与" not in project["characters"]
        assert script_review.review_status(pm.get_project_path("demo"), project, 1) == "confirmed"
        for content in (json.loads(plan.read_text(encoding="utf-8")), _formal_script(pm)):
            assert content["segments"][0]["characters_in_segment"] == ["裴将军"]

    async def test_confirm_conflicts_without_deadlock_when_rename_holds_plan_lock(
        self, tmp_path, video_request_facts, monkeypatch
    ):
        pm = _make_project(tmp_path, "narration")
        plan = _write_script_plan(pm, "narration", _narration_script_plan())
        _write_script(pm, _narration_script(_narration_script_segment("E1S01", characters_in_segment=["裴与"])))
        revision = (await _service(pm).get_state("demo", 1))["script_overwrite"]["revision"]

        plan_lock = plan.parent / f".{plan.name}.lock"
        confirm_validated = threading.Event()
        rename_holds_plan = threading.Event()
        confirm_at_commit_plan = threading.Event()
        rename_thread_id: int | None = None
        real_enter = portalocker.Lock.__enter__
        real_exit = portalocker.Lock.__exit__

        def synchronize_enter(lock: portalocker.Lock):
            if Path(lock.filename) == plan_lock:
                if threading.get_ident() == rename_thread_id:
                    assert confirm_validated.wait(5)
                    handle = real_enter(lock)
                    try:
                        rename_holds_plan.set()
                        assert confirm_at_commit_plan.wait(5), "确认未能在改名持规划锁时到达规划锁入口"
                    except BaseException:
                        lock.release()
                        raise
                    return handle
                if confirm_validated.is_set():
                    assert rename_holds_plan.wait(5)
                    confirm_at_commit_plan.set()
            return real_enter(lock)

        def synchronize_exit(lock: portalocker.Lock, *args):
            result = real_exit(lock, *args)
            if (
                Path(lock.filename) == plan_lock
                and threading.get_ident() != rename_thread_id
                and not confirm_validated.is_set()
            ):
                confirm_validated.set()
            return result

        def run_rename() -> None:
            nonlocal rename_thread_id
            rename_thread_id = threading.get_ident()
            pm.rename_asset("demo", "characters", "裴与", "裴将军")

        monkeypatch.setattr(portalocker.Lock, "__enter__", synchronize_enter)
        monkeypatch.setattr(portalocker.Lock, "__exit__", synchronize_exit)
        rename = asyncio.create_task(asyncio.to_thread(run_rename))
        try:
            with pytest.raises(ScriptReviewError) as exc_info:
                await _service(pm).confirm("demo", 1, overwrite_revision=revision)
        finally:
            confirm_validated.set()
            rename_holds_plan.set()
            confirm_at_commit_plan.set()
            await rename

        assert exc_info.value.code == "conversion_conflict"
        project = pm.load_project("demo")
        assert "裴将军" in project["characters"]
        assert "裴与" not in project["characters"]
        for content in (json.loads(plan.read_text(encoding="utf-8")), _formal_script(pm)):
            assert content["segments"][0]["characters_in_segment"] == ["裴将军"]

    async def test_rename_retries_lock_set_when_new_script_lands_before_project_lock(
        self, tmp_path, video_request_facts, monkeypatch
    ):
        pm = _make_project(tmp_path, "narration")
        pm.add_episode("demo", 2, "第二集", "scripts/episode_2.json")
        plan = _write_script_plan(pm, "narration", _narration_script_plan())

        project_lock = pm.get_project_path("demo") / ".project.json.lock"
        rename_before_project_lock = threading.Event()
        episode2_saved = threading.Event()
        rename_thread_id: int | None = None
        real_enter = portalocker.Lock.__enter__

        def pause_before_project_lock(lock: portalocker.Lock):
            if (
                threading.get_ident() == rename_thread_id
                and Path(lock.filename) == project_lock
                and not rename_before_project_lock.is_set()
            ):
                rename_before_project_lock.set()
                assert episode2_saved.wait(5)
            return real_enter(lock)

        def run_rename() -> None:
            nonlocal rename_thread_id
            rename_thread_id = threading.get_ident()
            pm.rename_asset("demo", "characters", "裴与", "裴将军")

        monkeypatch.setattr(portalocker.Lock, "__enter__", pause_before_project_lock)
        rename = asyncio.create_task(asyncio.to_thread(run_rename))
        try:
            assert await asyncio.to_thread(rename_before_project_lock.wait, 5)
            ep2_script = {
                **_narration_script(_narration_script_segment("E2S01", characters_in_segment=["裴与"])),
                "episode": 2,
                "title": "第二集",
            }
            await asyncio.to_thread(pm.save_script, "demo", ep2_script, "episode_2.json", validate=False)
        finally:
            episode2_saved.set()
            await rename

        project = pm.load_project("demo")
        assert "裴将军" in project["characters"]
        assert "裴与" not in project["characters"]
        assert json.loads(plan.read_text(encoding="utf-8"))["segments"][0]["characters_in_segment"] == ["裴将军"]
        ep2_path = pm.get_project_path("demo") / "scripts" / "episode_2.json"
        assert json.loads(ep2_path.read_text(encoding="utf-8"))["segments"][0]["characters_in_segment"] == ["裴将军"]

    async def test_drama_confirm_writes_every_plan_entry_pending_authoring(self, tmp_path, video_request_facts):
        pm = _make_project(tmp_path, "drama")
        plan = _admitted_drama_script_plan()
        second = json.loads(json.dumps(plan["scenes"][0], ensure_ascii=False))
        second["scene_id"] = "E1S02"
        plan["scenes"].append(second)
        _write_script_plan(pm, "drama", plan)
        svc = _service(pm)

        assert (await svc.get_state("demo", 1))["script_overwrite"] is None
        state = await svc.confirm("demo", 1)

        assert state["status"] == "confirmed"
        script = _formal_script(pm)
        assert [scene["scene_id"] for scene in script["scenes"]] == ["E1S01", "E1S02"]
        for scene in script["scenes"]:
            assert scene["pending_authoring"] is True
            assert scene["image_prompt"] is None
            assert scene["video_prompt"] is None
        assert [scene["scene_description"] for scene in script["scenes"]] == [
            entry["scene_description"] for entry in plan["scenes"]
        ]
        assert script["scenes"][0]["utterances"] == plan["scenes"][0]["utterances"]

    async def test_narration_confirm_writes_every_plan_entry_pending_authoring(self, tmp_path, video_request_facts):
        pm = _make_project(tmp_path, "narration")
        _write_script_plan(pm, "narration", _narration_script_plan())

        await _service(pm).confirm("demo", 1)

        [segment] = _formal_script(pm)["segments"]
        assert segment["segment_id"] == "E1S01"
        assert segment["novel_text"] == _narration_script_plan()["segments"][0]["novel_text"]
        assert segment["pending_authoring"] is True
        assert segment["image_prompt"] is None
        assert segment["video_prompt"] is None

    async def test_reference_confirm_takes_unit_text_and_duration_from_plan(self, tmp_path, video_request_facts):
        pm = _make_project(tmp_path, "drama", generation_mode="reference_video")
        _write_rv_script_plan(pm, _rv_script_plan())

        await _service(pm).confirm("demo", 1)

        [unit] = _formal_script(pm)["video_units"]
        planned = _rv_script_plan()["units"][0]
        assert unit["unit_id"] == "E1U1"
        assert unit["text"] == planned["text"]
        assert unit["duration_seconds"] == planned["duration_seconds"]
        assert unit["source_text"] == planned["source_text"]
        assert unit["pending_authoring"] is True

    async def test_existing_script_without_acknowledgement_is_refused_untouched(self, tmp_path):
        pm = _make_project(tmp_path, "narration")
        _write_script_plan(pm, "narration", _narration_script_plan())
        _write_script(
            pm,
            _narration_script(
                _narration_script_segment("E1S01", generated_assets={"storyboard_image": "storyboards/a.png"}),
                _narration_script_segment("E1S09", generated_assets={"video_clip": "videos/b.mp4"}),
            ),
        )
        before = (pm.get_project_path("demo") / "scripts" / "episode_1.json").read_bytes()
        svc = _service(pm)
        expected_overwrite = {
            "revision": script_review.published_revision(script_review.content_fingerprint_of_data(json.loads(before))),
            "entries": [
                {
                    "id": "E1S01",
                    "has_storyboard": True,
                    "has_video": False,
                    "has_narration_audio": False,
                    "has_end_frame": False,
                    "grid_id": None,
                },
                {
                    "id": "E1S09",
                    "has_storyboard": False,
                    "has_video": True,
                    "has_narration_audio": False,
                    "has_end_frame": False,
                    "grid_id": None,
                },
            ],
            "storyboard_count": 1,
            "video_count": 1,
            "narration_audio_count": 0,
            "end_frame_count": 0,
            "grid_member_count": 0,
            "grid_count": 0,
        }

        assert (await svc.get_state("demo", 1))["script_overwrite"] == expected_overwrite
        with pytest.raises(ScriptReviewError) as exc:
            await svc.confirm("demo", 1)

        assert exc.value.code == "overwrite_required"
        assert exc.value.overwrite == expected_overwrite
        assert (pm.get_project_path("demo") / "scripts" / "episode_1.json").read_bytes() == before
        assert script_review.stored_review(pm.load_project("demo"), 1) == {}

    @pytest.mark.parametrize("spelling", ["prefixed", "bare"])
    async def test_acknowledged_overwrite_replaces_script_and_forgets_old_entry_claims(
        self, tmp_path, video_request_facts, spelling: str
    ):
        pm = _make_project(tmp_path, "narration")
        _write_script_plan(pm, "narration", _narration_script_plan())
        _write_script(pm, _narration_script(_narration_script_segment("E1S01"), _narration_script_segment("E1S09")))
        adapter = ProjectArtifactManifestAdapter(pm.get_project_path("demo"))
        old_claims = {**_entry_claims("E1S01"), **_entry_claims("E1S09")}
        for key, entry in old_claims.items():
            adapter.put_entry(key, entry)

        svc = _service(pm)
        revision = (await svc.get_state("demo", 1))["script_overwrite"]["revision"]

        assert revision.startswith("sha256-v1:")
        if spelling == "bare":
            revision = revision.removeprefix("sha256-v1:")

        state = await svc.confirm("demo", 1, overwrite_revision=revision)

        assert state["status"] == "confirmed"
        [segment] = _formal_script(pm)["segments"]
        # E1S01 in the plan was already used by the old script; on conversion it gets a new ID after the largest one
        # used in this episode
        assert segment["segment_id"] == "E1S10"
        assert segment["pending_authoring"] is True
        assert segment["image_prompt"] is None
        snapshot = adapter.snapshot_entries()
        assert not old_claims.keys() & snapshot.keys()
        assert ArtifactKey.episode_script(1) in snapshot

    async def test_acknowledged_overwrite_moves_old_entries_to_the_project_trash(self, tmp_path, video_request_facts):
        """After overwriting, the old entries' media and version history move to the project trash: new entries get
        new IDs and do not inherit old history; removed entries are moved away too.
        """
        pm = _make_project(tmp_path, "narration")
        _write_script_plan(pm, "narration", _narration_script_plan())
        _write_script(pm, _narration_script(_narration_script_segment("E1S01"), _narration_script_segment("E1S09")))
        project_path = pm.get_project_path("demo")
        versions = VersionManager(project_path)
        for entry_id in ("E1S01", "E1S09"):
            for resource_type in ("storyboards", "end_frames", "videos", "audio"):
                current = project_path / resource_relative_path(resource_type, entry_id)
                current.parent.mkdir(parents=True, exist_ok=True)
                current.write_bytes(b"old-" + resource_type.encode())
                versions.add_version(resource_type, entry_id, "旧提示词", source_file=current)

        await _confirm_over_existing_script(pm)

        for entry_id in ("E1S01", "E1S09"):
            for resource_type in ("storyboards", "end_frames", "videos", "audio"):
                assert not versions.has_versions(resource_type, entry_id)
                assert not (project_path / resource_relative_path(resource_type, entry_id)).exists()
        [record] = project_trash.list_records(project_path)
        assert record.object["kind"] == "script_overwrite"
        assert record.download_only
        assert not record.has_snapshot
        for entry_id in ("E1S01", "E1S09"):
            for resource_type in ("storyboards", "end_frames", "videos", "audio"):
                rel = resource_relative_path(resource_type, entry_id)
                with project_trash.open_record_file(project_path, record.id, rel)[0] as handle:
                    assert handle.read() == b"old-" + resource_type.encode()
        with project_trash.open_record_file(project_path, record.id, "versions/versions.json")[0] as metadata:
            history = json.load(metadata)
        assert set(history["storyboards"]) == {"E1S01", "E1S09"}
        assert set(versions.snapshot_files(history)).issubset(record.files)

    async def test_acknowledged_overwrite_keeps_old_entries_without_media_recoverable(
        self, tmp_path, video_request_facts
    ):
        """On overwrite every old shot is handled as a structural removal: old text-only entries without generated
        media also become deletion records.
        """
        pm = _make_project(tmp_path, "narration")
        _write_script_plan(pm, "narration", _narration_script_plan())
        _write_script(pm, _narration_script(_narration_script_segment("E1S01"), _narration_script_segment("E1S09")))
        project_path = pm.get_project_path("demo")

        rel = "scripts/episode_1.json"
        old = (project_path / rel).read_bytes()
        await _confirm_over_existing_script(pm)

        [record] = project_trash.list_records(project_path)
        assert record.files == (rel,)
        with project_trash.open_record_file(project_path, record.id, rel)[0] as handle:
            assert handle.read() == old

    async def test_overwrite_is_refused_untouched_when_version_history_is_unreadable(
        self, tmp_path, video_request_facts
    ):
        """Moving old entries to the project trash is part of the overwrite: when the version records are unreadable,
        the whole overwrite writes nothing and the script and old media stay as they are.
        """
        pm = _make_project(tmp_path, "narration")
        _write_script_plan(pm, "narration", _narration_script_plan())
        _write_script(pm, _narration_script(_narration_script_segment("E1S01")))
        project_path = pm.get_project_path("demo")
        current = project_path / resource_relative_path("storyboards", "E1S01")
        current.parent.mkdir(parents=True, exist_ok=True)
        current.write_bytes(b"old")
        (project_path / "versions" / "history.sqlite3").write_bytes(b"broken history")
        before = (project_path / "scripts" / "episode_1.json").read_bytes()

        with pytest.raises(ScriptReviewError):
            await _confirm_over_existing_script(pm)

        assert (project_path / "scripts" / "episode_1.json").read_bytes() == before
        assert current.read_bytes() == b"old"
        assert project_trash.list_records(project_path) == []

    async def test_acknowledgement_of_an_outdated_script_is_refused_with_the_current_listing(self, tmp_path):
        """An acknowledgement only matches the listed final script: if the final script changed after listing, a
        confirmation with the old version is refused again with the new listing.
        """
        pm = _make_project(tmp_path, "narration")
        _write_script_plan(pm, "narration", _narration_script_plan())
        _write_script(pm, _narration_script(_narration_script_segment("E1S01")))
        svc = _service(pm)
        listed_revision = (await svc.get_state("demo", 1))["script_overwrite"]["revision"]
        _write_script(
            pm,
            _narration_script(
                _narration_script_segment("E1S01", generated_assets={"video_clip": "videos/scene_E1S01.mp4"})
            ),
        )
        before = (pm.get_project_path("demo") / "scripts" / "episode_1.json").read_bytes()

        with pytest.raises(ScriptReviewError) as exc:
            await svc.confirm("demo", 1, overwrite_revision=listed_revision)

        assert exc.value.code == "overwrite_required"
        assert exc.value.overwrite is not None
        assert exc.value.overwrite["revision"] != listed_revision
        assert exc.value.overwrite["video_count"] == 1
        assert (pm.get_project_path("demo") / "scripts" / "episode_1.json").read_bytes() == before
        assert script_review.stored_review(pm.load_project("demo"), 1) == {}

    async def test_binding_lost_with_another_episode_at_the_canonical_path_is_refused(
        self, tmp_path, video_request_facts
    ):
        """The bound file is gone and the canonical path holds another episode's script: confirmation is refused before
        writing, and neither that episode's script nor this episode's binding is touched.

        Episodes skipped by the migration have exactly this shape. Falling back to the canonical path would make
        confirmation fully rebuild another episode's live script and bind this episode to it.
        """
        pm = _make_project(tmp_path, "narration")
        _write_script_plan(pm, "narration", _narration_script_plan())
        project_path = pm.get_project_path("demo")
        foreign = {**_narration_script(_narration_script_segment("E2S01")), "episode": 2}
        atomic_write_json(project_path / "scripts" / "episode_1.json", foreign)

        def _rebind(project: dict) -> None:
            find_episode(project, 1)["script_file"] = "scripts/custom.json"

        pm.update_project("demo", _rebind)
        svc = _service(pm)

        assert (await svc.get_state("demo", 1))["script_overwrite"] is None
        with pytest.raises(ScriptReviewError) as exc:
            await svc.confirm("demo", 1)

        assert exc.value.code == "foreign_formal_script"
        assert exc.value.script_filename == "episode_1.json"
        assert json.loads((project_path / "scripts" / "episode_1.json").read_text(encoding="utf-8")) == foreign
        assert find_episode(pm.load_project("demo"), 1)["script_file"] == "scripts/custom.json"
        assert script_review.stored_review(pm.load_project("demo"), 1) == {}

    async def test_unresolvable_video_model_is_refused_with_a_configuration_hint(self, tmp_path):
        """The confirm conversion must determine shot duration options: when video request facts cannot be resolved,
        confirmation is refused, carrying the facts' problem code and params.
        """
        pm = _make_project(tmp_path, "narration")
        _write_script_plan(pm, "narration", _narration_script_plan())
        svc = _service(pm)

        with pytest.raises(ScriptReviewError) as exc:
            await svc.confirm("demo", 1)

        assert exc.value.code == "video_request_facts"
        assert exc.value.problem is not None
        assert exc.value.problem.code == "video_capability_unavailable"
        assert exc.value.problem.parameters() == {"capability": "i2v"}
        assert not (pm.get_project_path("demo") / "scripts" / "episode_1.json").exists()
        assert (await svc.get_state("demo", 1))["status"] == "pending_review"

    async def test_refused_conversion_records_no_confirmation(self, tmp_path):
        pm = _make_project(tmp_path, "drama")
        _write_script_plan(pm, "drama", _drama_script_plan())

        with pytest.raises(ScriptReviewError) as exc:
            await _service(pm).confirm("demo", 1)

        assert exc.value.code == "speech_admission"
        assert not (pm.get_project_path("demo") / "scripts" / "episode_1.json").exists()
        assert (await _service(pm).get_state("demo", 1))["status"] == "pending_review"

    async def test_script_plan_rewritten_during_materialization_is_a_conflict(
        self, tmp_path, monkeypatch, video_request_facts
    ):
        import lib.script.script_generator as script_generator_module

        pm = _make_project(tmp_path, "narration")
        plan = _narration_script_plan()
        plan_path = _write_script_plan(pm, "narration", plan)
        rewritten = json.loads(json.dumps(plan, ensure_ascii=False))
        rewritten["segments"][0]["novel_text"] = "确认途中被改写的正文。"
        read_overwrite = script_generator_module.formal_script_overwrite

        def rewrite_plan_then_read_overwrite(project_path: Path, project: dict, episode: int):
            # After materialization has loaded and checked the plan but before writing, another entry wrote a new plan.
            atomic_write_json(plan_path, rewritten)
            return read_overwrite(project_path, project, episode)

        monkeypatch.setattr(script_generator_module, "formal_script_overwrite", rewrite_plan_then_read_overwrite)

        with pytest.raises(ScriptReviewError) as exc:
            await _service(pm).confirm("demo", 1)

        assert exc.value.code == "conversion_conflict"
        assert not (pm.get_project_path("demo") / "scripts" / "episode_1.json").exists()
        assert script_review.stored_review(pm.load_project("demo"), 1) == {}


class TestNarrationGateFlow:
    async def test_pending_then_confirm(self, tmp_path, video_request_facts):
        pm = _make_project(tmp_path, "narration")
        svc = _service(pm)
        _write_script_plan(pm, "narration", _narration_script_plan())

        state = await svc.get_state("demo", 1)
        assert state["status"] == "pending_review"
        assert state["content"]["segments"][0]["novel_text"].startswith("裴与")

        assert (await svc.confirm("demo", 1))["status"] == "confirmed"

    async def test_saving_confirmed_novel_text_is_rejected_until_rerun(self, tmp_path, video_request_facts):
        pm = _make_project(tmp_path, "narration")
        svc = _service(pm)
        path = _write_script_plan(pm, "narration", _narration_script_plan())
        await svc.confirm("demo", 1)
        before = path.read_bytes()

        edited = _narration_script_plan()
        edited["segments"][0]["novel_text"] = "裴与出征后的第三年。"
        with pytest.raises(ScriptReviewError) as exc:
            await svc.save_content("demo", 1, edited)
        assert exc.value.code == "script_plan_confirmed"
        assert path.read_bytes() == before

        rerun = _narration_script_plan()
        rerun["segments"][0]["duration_seconds"] = 8
        _write_script_plan(pm, "narration", rerun)
        await svc.save_content("demo", 1, edited)
        assert (await svc.get_state("demo", 1))["status"] == "pending_review"


class TestReferenceVideoGateFlow:
    async def test_no_script_plan_then_pending_then_confirmed(self, tmp_path, video_request_facts):
        pm = _make_project(tmp_path, "drama", generation_mode="reference_video")
        svc = _service(pm)
        project_path = pm.get_project_path("demo")

        # script_plan not produced
        assert (await svc.get_state("demo", 1))["status"] == "no_script_plan"

        # script_plan produced -> reviewable intermediate state, prompt_authoring blocked
        _write_rv_script_plan(pm, _rv_script_plan())
        state = await svc.get_state("demo", 1)
        assert state["status"] == "pending_review"
        assert state["content"]["units"][0]["unit_id"] == "E1U01"
        assert state["content"]["units"][0]["text"].startswith("@[阿离]")
        assert script_review.review_status(project_path, pm.load_project("demo"), 1) == "pending_review"

        # Confirm -> released
        confirmed = await svc.confirm("demo", 1)
        assert confirmed["status"] == "confirmed"
        assert confirmed["confirmed_at"]
        assert script_review.review_status(project_path, pm.load_project("demo"), 1) == "confirmed"

    async def test_saving_confirmed_units_is_rejected_without_writing(self, tmp_path, video_request_facts):
        pm = _make_project(tmp_path, "drama", generation_mode="reference_video")
        svc = _service(pm)
        path = _write_rv_script_plan(pm, _rv_script_plan())
        await svc.confirm("demo", 1)
        before = path.read_bytes()

        edited = _rv_script_plan()
        edited["units"][0]["text"] = "@[阿离] 收伞。"
        with pytest.raises(ScriptReviewError) as exc:
            await svc.save_content("demo", 1, edited)

        assert exc.value.code == "script_plan_confirmed"
        assert path.read_bytes() == before
        assert (await svc.get_state("demo", 1))["status"] == "confirmed"

    async def test_editing_unit_text_after_rerun_keeps_review_pending(self, tmp_path, video_request_facts):
        """Editing unit text after a rerun stays pending review; the text is the only content on disk, and reference
        images do not get a copy written with it.
        """
        pm = _make_project(tmp_path, "drama", generation_mode="reference_video")
        pm.add_scenes_batch("demo", {"屋檐": {"description": "雨夜屋檐"}})
        svc = _service(pm)
        _write_rv_script_plan(pm, _rv_script_plan())
        await svc.confirm("demo", 1)
        rerun = _rv_script_plan()
        rerun["units"][0]["text"] = "@[阿离] 立于屋檐下。"
        _write_rv_script_plan(pm, rerun)
        assert (await svc.get_state("demo", 1))["status"] == "pending_review"

        edited = _rv_script_plan()
        edited["units"][0]["text"] = "@[阿离] 立于屋檐下。\n镜头扫过 @[屋檐]。"
        await svc.save_content("demo", 1, edited)

        state = await svc.get_state("demo", 1)
        assert state["status"] == "pending_review"
        unit = state["content"]["units"][0]
        assert unit["text"] == edited["units"][0]["text"]
        assert "references" not in unit

    async def test_confirm_rejects_unit_duration_out_of_range(self, tmp_path, video_request_facts):
        """Corrupt script_plan (unit duration out of range) -> confirmation refused by structural validation,
        prompt_authoring not released.
        """
        pm = _make_project(tmp_path, "drama", generation_mode="reference_video")
        svc = _service(pm)
        bad = _rv_script_plan()
        bad["units"][0]["duration_seconds"] = 9999
        _write_rv_script_plan(pm, bad)
        with pytest.raises(ScriptReviewError) as exc:
            await svc.confirm("demo", 1)
        assert exc.value.code == "invalid_content"

    async def test_confirm_rejects_text_with_unregistered_mention(self, tmp_path, video_request_facts):
        """When an asset referenced in a picture slot of the body text is neither registered nor a new asset registered
        for this episode, confirmation is refused, naming the unit and the name.
        """
        pm = _make_project(tmp_path, "drama", generation_mode="reference_video")
        svc = _service(pm)
        candidate = _rv_script_plan()
        candidate["units"][0]["text"] = "@[酒馆] 的木门被风吹开。"
        _write_rv_script_plan(pm, candidate)

        with pytest.raises(ScriptReviewError) as exc:
            await svc.confirm("demo", 1)

        assert exc.value.code == "unregistered_references"
        assert exc.value.message == "E1U01: 酒馆"

    async def test_confirm_rejects_speech_problem_in_an_unmarked_unit(self, tmp_path, video_request_facts):
        """Speech admission applies to all units, not just those marked needs_replan: a unit with both character
        dialogue and unattributed narration cannot stack two audio tracks on one video, so it must be refused at
        confirmation.
        """
        pm = _make_project(tmp_path, "drama", generation_mode="reference_video")
        svc = _service(pm)
        candidate = _rv_script_plan()
        candidate["units"][0]["text"] = "@[阿离] 立于屋檐下。@[阿离]{雨要停了。}\n{雨声渐歇。}"
        _write_rv_script_plan(pm, candidate)

        with pytest.raises(ScriptReviewError) as exc:
            await svc.confirm("demo", 1)

        assert exc.value.code == "speech_admission"

    @pytest.mark.parametrize("supported_durations", [(4, 6, 8), (4, 8)])
    async def test_confirm_names_the_off_tier_unit_by_position(
        self, tmp_path, set_video_request_facts, supported_durations
    ):
        """A unit whose confirmed duration was narrowed out: reported by its unit position in the script plan with the
        current duration and available options; the reason carries no internal unit ID.
        """
        set_video_request_facts(_narrowed_rv_facts(supported_durations))
        pm = _make_project(tmp_path, "drama", generation_mode="reference_video")
        _write_rv_script_plan(pm, _off_tier_rv_script_plan())

        with pytest.raises(ScriptReviewError) as exc:
            await _service(pm).confirm("demo", 1)

        assert exc.value.code == "duration_off_tier"
        assert exc.value.params == {"position": 2, "duration_seconds": 6, "tiers": "4 / 8"}
        assert "video unit 2" in exc.value.message
        assert "E1U02" not in exc.value.message
        assert not (pm.get_project_path("demo") / "scripts" / "episode_1.json").exists()
        assert (await _service(pm).get_state("demo", 1))["status"] == "pending_review"

    @pytest.mark.parametrize("supported_durations", [(4, 6, 8), (4, 8)])
    async def test_confirm_tool_reports_the_off_tier_unit_by_position(
        self, tmp_path, set_video_request_facts, supported_durations
    ):
        """Agent entry: in the same scenario the failure reason is explained by unit position, without the internal
        unit ID.
        """
        set_video_request_facts(_narrowed_rv_facts(supported_durations))
        pm = _make_project(tmp_path, "drama", generation_mode="reference_video")
        _write_rv_script_plan(pm, _off_tier_rv_script_plan())
        ctx = ToolHarness(
            project_name="demo",
            data_root=tmp_path / "projects",
            pm=pm,
            config_resolver=cast(ConfigResolver, FakeConfigResolver()),
        )

        refused = await run_declared_tool(CONFIRM_SCRIPT_REVIEW, ctx, {"episode_id": 1})

        assert refused.problem is not None
        assert "video unit 2" in refused.problem.detail
        assert "6s" in refused.problem.detail
        assert "[4, 8]" in refused.problem.detail
        assert "E1U02" not in refused.problem.detail

    async def test_confirm_other_conversion_refusals_stay_generic(self, tmp_path, video_request_facts):
        """Conversion refusals other than off-tier duration still use the generic conversion_refused."""
        pm = _make_project(tmp_path, "drama", generation_mode="reference_video")
        plan = _rv_script_plan()
        plan["units"].append(dict(plan["units"][0]))
        _write_rv_script_plan(pm, plan)

        with pytest.raises(ScriptReviewError) as exc:
            await _service(pm).confirm("demo", 1)

        assert exc.value.code == "conversion_refused"
        assert "duplicate unit_id" in exc.value.message

    async def test_reference_duration_tiers_take_narrowed_with_reference_durations(
        self, tmp_path, set_video_request_facts
    ):
        """The gate's dropdown tiers are those narrowed by the r2v facts, not the declared set - the same yardstick as
        the validation before prompt_authoring writes.

        Veo 3.1 at 1080p only accepts 8 s; if the declared set were exposed, users could pick 4/6 s, neither save
        nor confirm would stop it, and only prompt_authoring would hard-reject - content the user already confirmed
        would fail only after paying.
        """
        set_video_request_facts(
            {
                "r2v": make_video_request_facts(
                    route="reference_video",
                    generation_type="r2v",
                    resolution="1080p",
                    supported_durations=(4, 6, 8),
                    allowed_durations=(8,),
                    excluded_durations=(4, 6),
                ),
                "i2v": VideoRequestFactsFailure("reference_capability_unavailable", (("capability", "i2v"),)),
            }
        )
        pm = _make_project(tmp_path, "drama", generation_mode="reference_video")
        svc = _service(pm)

        tiers = await svc.get_reference_duration_tiers("demo", 1)
        assert tiers == {"with_references": [8], "units": {}}

    async def test_reference_duration_tiers_report_each_plan_unit_bucket(self, tmp_path, set_video_request_facts):
        """The panel's per-unit tiers follow the server-side bucket: a unit with a registered character but no sheet
        lands in i2v and names the unusable reference.
        """
        set_video_request_facts(
            {
                "i2v": make_video_request_facts(
                    route="reference_video",
                    generation_type="i2v",
                    supported_durations=(5, 10),
                    allowed_durations=(5, 10),
                ),
                "r2v": make_video_request_facts(
                    route="reference_video",
                    generation_type="r2v",
                    supported_durations=(4, 6, 8),
                    allowed_durations=(8,),
                ),
            }
        )
        pm = _make_project(tmp_path, "drama", generation_mode="reference_video")
        plan = _rv_script_plan()
        plan["units"].append(
            {"unit_id": "E1U02", "text": "空镜：雨停了。", "duration_seconds": 5, "source_text": "雨停了。"}
        )

        tiers = await _service(pm).get_reference_duration_tiers("demo", 1, plan["units"])

        assert tiers is not None
        units = tiers["units"]
        assert set(units) == {"E1U01", "E1U02"}
        assert (units["E1U01"]["declared_capability"], units["E1U01"]["hydrated_capability"]) == ("r2v", "i2v")
        assert units["E1U01"]["unavailable_references"] == [
            {"type": "character", "name": "阿离"},
            {"type": "character", "name": "裴与"},
        ]
        assert units["E1U01"]["allowed_durations"] == [5, 10]
        assert [problem["code"] for problem in units["E1U01"]["problems"]] == [
            "reference_asset_missing",
            "reference_capability_changed",
        ]
        assert units["E1U02"]["hydrated_capability"] == "i2v"
        assert units["E1U02"]["allowed_durations"] == [5, 10]
        assert units["E1U02"]["problems"] == []

    async def test_no_image_i2v_tier_is_available_in_review_state(self, tmp_path, set_video_request_facts):
        """Units without references take tiers from the i2v bucket facts: seconds unique to i2v are kept in both the
        read-time migration and the panel tiers.
        """
        set_video_request_facts(
            {
                "r2v": make_video_request_facts(route="reference_video", generation_type="r2v"),
                "i2v": make_video_request_facts(
                    route="reference_video",
                    generation_type="i2v",
                    provider_id="ark",
                    model_id="doubao-seedance-2-0-260128",
                    supported_durations=(5, 10),
                    allowed_durations=(5, 10),
                ),
            }
        )
        pm = _make_project(tmp_path, "drama", generation_mode="reference_video")
        plan = _rv_script_plan()
        plan["units"][0]["duration_seconds"] = 5
        plan["units"][0]["text"] = "镜头1：空镜，晨光照亮街道。"
        _write_rv_script_plan(pm, plan)
        service = _service(pm)

        state = await service.get_state("demo", 1)
        tiers = await service.get_reference_duration_tiers("demo", 1, plan["units"])

        assert state["content"]["units"][0]["duration_seconds"] == 5
        assert 5 in state["supported_durations"]
        assert tiers["units"]["E1U01"]["allowed_durations"] == [5, 10]
        assert 5 not in tiers["with_references"]

    @pytest.mark.parametrize("operation", ["read", "confirm"])
    async def test_unknown_i2v_preserves_no_image_legacy_duration(self, tmp_path, set_video_request_facts, operation):
        """When the i2v bucket facts cannot be resolved: the read-time migration does not rewrite seconds of units
        without references using r2v tiers, and confirmation is refused with the i2v problem code.
        """
        set_video_request_facts(
            {
                "r2v": make_video_request_facts(route="reference_video", generation_type="r2v"),
                "i2v": VideoRequestFactsFailure("reference_capability_unavailable", (("capability", "i2v"),)),
            }
        )
        pm = _make_project(tmp_path, "drama", generation_mode="reference_video")
        plan = {
            "units": [
                {
                    "unit_id": "E1U01",
                    "text": "镜头1：空镜，街道渐亮。",
                    "duration_seconds": 5,
                    "source_text": "原文",
                    "duration_override": False,
                }
            ]
        }
        path = _write_rv_script_plan(pm, plan)
        service = _service(pm)

        if operation == "confirm":
            with pytest.raises(ScriptReviewError) as exc:
                await service.confirm("demo", 1)
            assert exc.value.code == "video_request_facts"
            assert exc.value.problem is not None
            assert exc.value.problem.code == "reference_capability_unavailable"

        state = await service.get_state("demo", 1)
        tiers = await service.get_reference_duration_tiers("demo", 1, plan["units"])

        assert state["content"]["units"][0]["duration_seconds"] == 5
        assert json.loads(path.read_text())["units"][0]["duration_seconds"] == 5
        assert state["supported_durations"] is None
        assert tiers["units"]["E1U01"]["allowed_durations"] is None
        assert tiers["units"]["E1U01"]["problem"]["code"] == "reference_capability_unavailable"

    async def test_reference_duration_tiers_none_when_with_reference_facts_unresolved(self, tmp_path):
        """None when the r2v bucket's video request facts cannot be resolved; the presentation layer stays read-only and
        borrows no declared set to offer options.
        """
        pm = _make_project(tmp_path, "drama", generation_mode="reference_video")
        svc = _service(pm)

        assert await svc.get_reference_duration_tiers("demo", 1) is None

    async def test_reference_duration_tiers_none_for_non_reference_video_episode(self, tmp_path, video_request_facts):
        """Non-reference_video variants evaluate no facts and return None directly - the criterion is the method's own
        script_plan_kind, not callers short-circuiting on whether get_state.supported_durations is non-None.
        """
        pm = _make_project(tmp_path, "drama")
        svc = _service(pm)

        assert await svc.get_reference_duration_tiers("demo", 1) is None

    async def test_reference_duration_tiers_take_custom_provider_facts(self, tmp_path, set_video_request_facts):
        """Custom providers (``custom-`` prefix) are not in ``PROVIDER_REGISTRY``: the only source of the tier table
        is the video request facts, and the tiers from the r2v facts go into the panel unchanged.
        """
        set_video_request_facts(
            {
                "r2v": make_video_request_facts(
                    route="reference_video",
                    generation_type="r2v",
                    provider_id="custom-acme",
                    model_id="acme-video",
                    supported_durations=(5, 10),
                    allowed_durations=(5, 10),
                ),
                "i2v": VideoRequestFactsFailure("reference_capability_unavailable", (("capability", "i2v"),)),
            }
        )
        pm = _make_project(tmp_path, "drama", generation_mode="reference_video")
        svc = _service(pm)

        tiers = await svc.get_reference_duration_tiers("demo", 1)
        assert tiers == {"with_references": [5, 10], "units": {}}


class TestReferenceVideoScriptPlanMigration:
    """One-time consolidation migration on the gate side for existing script_plan drafts (per-shot durations)."""

    @staticmethod
    def _legacy_script_plan(seconds: int = 8) -> dict:
        """Pre-consolidation shape: the body is already in v9 form but still carries the retired ``duration_override``
        marker.
        """
        legacy = _rv_script_plan()
        legacy["units"][0]["duration_seconds"] = seconds
        legacy["units"][0]["duration_override"] = False
        return legacy

    async def test_migration_takes_slot_so_prompt_authoring_never_sees_a_non_member_duration(
        self, tmp_path, set_video_request_facts
    ):
        """Seconds written by the content review migration must be tier members, not just "within the structural range".

        The migration is idempotent and one-time; whoever runs first decides the final value, and the normal product
        flow does content review before generation: if content review wrote a non-tier value within the structural
        range, prompt_authoring's enum schema would then hard-reject, and the user could neither see nor fix the
        problem in the gate.
        So content review and generation use the same tier table.
        """
        set_video_request_facts(
            make_video_request_facts(
                route="reference_video",
                generation_type="i2v",
                supported_durations=(4, 8, 12),
                allowed_durations=(4, 8, 12),
            )
        )
        pm = _make_project(tmp_path, "drama", generation_mode="reference_video")
        svc = _service(pm)
        legacy = self._legacy_script_plan()
        # 10 s is within the structural range but not a tier member - a structural-only clamp would freeze it as is.
        legacy["units"][0]["duration_seconds"] = 10
        path = _write_rv_script_plan(pm, legacy)

        assert (await svc.get_state("demo", 1))["content"]["units"][0]["duration_seconds"] == 12
        assert json.loads(path.read_text(encoding="utf-8"))["units"][0]["duration_seconds"] == 12

    async def test_custom_provider_draft_migration_takes_slot_from_facts(self, tmp_path, set_video_request_facts):
        """Custom providers (``custom-`` prefix) are not in ``PROVIDER_REGISTRY``: only video request facts can provide
        the tier table.

        Read-time consolidation picks tiers from the facts' declared set, so the written seconds are tier members and
        prompt_authoring's enum schema will not hard-reject; ``supported_durations`` carries the same tiers, so the
        panel's options and the consolidated value share one source.
        """
        set_video_request_facts(
            make_video_request_facts(
                route="reference_video",
                generation_type="i2v",
                provider_id="custom-acme",
                model_id="acme-video",
                supported_durations=(5, 10),
                allowed_durations=(5, 10),
            )
        )
        pm = _make_project(tmp_path, "drama", generation_mode="reference_video")
        svc = _service(pm)
        legacy = self._legacy_script_plan()
        # 7 s is within the structural range but not a member of [5, 10].
        legacy["units"][0]["duration_seconds"] = 7
        path = _write_rv_script_plan(pm, legacy)

        state = await svc.get_state("demo", 1)
        assert state["content"]["units"][0]["duration_seconds"] == 10
        assert state["supported_durations"] == [5, 10]
        assert json.loads(path.read_text(encoding="utf-8"))["units"][0]["duration_seconds"] == 10

    async def test_custom_provider_direct_confirm_takes_slot_from_facts(self, tmp_path, set_video_request_facts):
        """When the Agent / API bypasses get_state and confirms directly, consolidation also uses the facts' tiers - if
        the two entries disagreed, whichever runs first would freeze a non-tier value on disk (the migration is
        idempotent and one-time).
        """
        set_video_request_facts(
            make_video_request_facts(
                route="reference_video",
                generation_type="i2v",
                provider_id="custom-acme",
                model_id="acme-video",
                supported_durations=(5, 10),
                allowed_durations=(5, 10),
            )
        )
        pm = _make_project(tmp_path, "drama", generation_mode="reference_video")
        svc = _service(pm)
        legacy = self._legacy_script_plan()
        legacy["units"][0]["duration_seconds"] = 7
        _write_rv_script_plan(pm, legacy)

        state = await svc.confirm("demo", 1)
        assert state["status"] == "confirmed"
        assert state["content"]["units"][0]["duration_seconds"] == 10

    async def test_migration_falls_back_to_structural_clamp_without_video_backend(
        self, tmp_path, set_video_request_facts
    ):
        """Project without a resolvable video model configured: the tier table is unavailable, so fall back to the
        structural range clamp rather than blocking draft loading.
        """
        set_video_request_facts(VideoRequestFactsFailure("reference_capability_unavailable", (("capability", "i2v"),)))
        pm = _make_project(tmp_path, "drama", generation_mode="reference_video")
        svc = _service(pm)
        legacy = self._legacy_script_plan()
        legacy["units"][0]["duration_seconds"] = 10

        _write_rv_script_plan(pm, legacy)
        assert (await svc.get_state("demo", 1))["content"]["units"][0]["duration_seconds"] == 10

    async def test_legacy_draft_is_migrated_on_read_and_written_back(self, tmp_path, video_request_facts):
        """Reading the state consolidates: the retired ``duration_override`` is stripped, the unit duration is kept,
        written once, and a second read does not rewrite.
        """
        pm = _make_project(tmp_path, "drama", generation_mode="reference_video")
        svc = _service(pm)
        path = _write_rv_script_plan(pm, self._legacy_script_plan())

        unit = (await svc.get_state("demo", 1))["content"]["units"][0]
        assert unit["duration_seconds"] == 8
        assert "duration_override" not in unit

        on_disk = json.loads(path.read_text(encoding="utf-8"))
        assert on_disk["units"][0]["duration_seconds"] == 8
        assert "duration_override" not in on_disk["units"][0]

        # Idempotent: a second read does not rewrite the stored content.
        before = path.read_bytes()
        await svc.get_state("demo", 1)
        assert path.read_bytes() == before

    async def test_legacy_draft_can_be_confirmed_and_saved(self, tmp_path, video_request_facts):
        """After consolidation, existing drafts can be confirmed and saved in the gate - before migration both hit
        structural validation (the unit carries a retired field).
        """
        pm = _make_project(tmp_path, "drama", generation_mode="reference_video")
        svc = _service(pm)
        _write_rv_script_plan(pm, self._legacy_script_plan())

        edited = (await svc.get_state("demo", 1))["content"]
        edited["units"][0]["text"] = "@[阿离] 收伞。"
        assert (await svc.save_content("demo", 1, edited))["status"] == "pending_review"

        confirmed = await svc.confirm("demo", 1)
        assert confirmed["status"] == "confirmed"

    async def test_confirm_survives_migration_without_reopening_review(self, tmp_path, video_request_facts):
        """Migration is mechanical consolidation, not a content edit: confirmed episodes do not go back to pending
        review because of loading.
        """
        pm = _make_project(tmp_path, "drama", generation_mode="reference_video")
        svc = _service(pm)
        legacy = self._legacy_script_plan()
        path = _write_rv_script_plan(pm, legacy)

        # First record a confirmation fingerprint on the pre-consolidation content (simulating an episode reviewed
        # before the upgrade).
        def _confirm_legacy(p: dict) -> None:
            script_review.apply_confirmation(p, 1, script_review.content_fingerprint(path), "2026-01-01T00:00:00Z")

        pm.update_project("demo", _confirm_legacy)
        assert (await svc.get_state("demo", 1))["status"] == "confirmed"

        state = await svc.get_state("demo", 1)
        assert state["status"] == "confirmed"
        assert state["confirmed_at"] == "2026-01-01T00:00:00Z"
        assert state["content"]["units"][0]["duration_seconds"] == 8

    async def test_confirm_reopens_review_when_migration_clamps_duration(self, tmp_path, set_video_request_facts):
        """A migration with warnings (duration rewritten by clamp) is not pure format consolidation: confirmed episodes
        must wait for review again, not carry the confirmation over like pure structural consolidation - the
        clamped seconds are not the value the user saw when confirming.
        """
        set_video_request_facts(
            make_video_request_facts(
                route="reference_video",
                generation_type="i2v",
                supported_durations=(4, 8, 12),
                allowed_durations=(4, 8, 12),
            )
        )
        pm = _make_project(tmp_path, "drama", generation_mode="reference_video")
        svc = _service(pm)
        legacy = self._legacy_script_plan()
        # 90 s exceeds the largest tier (12 s); the migration picks a tier, rewrites, and records a warning.
        legacy["units"][0]["duration_seconds"] = 90
        path = _write_rv_script_plan(pm, legacy)

        def _confirm_legacy(p: dict) -> None:
            script_review.apply_confirmation(p, 1, script_review.content_fingerprint(path), "2026-01-01T00:00:00Z")

        pm.update_project("demo", _confirm_legacy)

        state = await svc.get_state("demo", 1)
        assert state["status"] == "pending_review"
        assert state["content"]["units"][0]["duration_seconds"] == 12

    async def test_clamping_migration_reopens_review_for_grandfathered_episode(self, tmp_path, set_video_request_facts):
        """An existing episode that never stored a confirmation fingerprint and was released by the grandfather rule
        (prompt_authoring exists): after the migration clamps and rewrites the duration it must wait for review
        again - the migration writes idempotently and retries produce no warnings, so without a mismatch marker,
        later generation would silently adopt values the user never saw.
        """
        set_video_request_facts(
            make_video_request_facts(
                route="reference_video",
                generation_type="i2v",
                supported_durations=(4, 8, 12),
                allowed_durations=(4, 8, 12),
            )
        )
        pm = _make_project(tmp_path, "drama", generation_mode="reference_video")
        svc = _service(pm)
        legacy = self._legacy_script_plan()
        legacy["units"][0]["duration_seconds"] = 90
        _write_rv_script_plan(pm, legacy)
        _write_prompt_authoring(pm)

        state = await svc.get_state("demo", 1)
        assert state["status"] == "pending_review"
        # An idempotent re-read does not put the state back to grandfather release: the mismatch marker is persisted.
        assert (await svc.get_state("demo", 1))["status"] == "pending_review"

    async def test_clamping_migration_marker_survives_interrupted_project_write(
        self, tmp_path, monkeypatch, set_video_request_facts
    ):
        """The migration does two writes, "project mismatch marker + draft": after the project write fails, a retry
        must still converge to pending review.

        If the draft were written first, the retry would judge changed=False and the marker could never be added, so
        a grandfathered episode would stay confirmed with the clamped duration; if the marker is written first, the
        draft still has pre-migration content, and a retry reruns the migration and self-heals.
        """
        set_video_request_facts(
            make_video_request_facts(
                route="reference_video",
                generation_type="i2v",
                supported_durations=(4, 8, 12),
                allowed_durations=(4, 8, 12),
            )
        )
        pm = _make_project(tmp_path, "drama", generation_mode="reference_video")
        svc = _service(pm)
        legacy = self._legacy_script_plan()
        legacy["units"][0]["duration_seconds"] = 90
        _write_rv_script_plan(pm, legacy)
        _write_prompt_authoring(pm)

        original_update = pm.update_project
        failed: list[int] = []

        def _fail_first_project_write(*args, **kwargs):
            if not failed:
                failed.append(1)
                raise OSError("project write interrupted")
            return original_update(*args, **kwargs)

        monkeypatch.setattr(pm, "update_project", _fail_first_project_write)

        with pytest.raises(OSError, match=r"project write interrupted"):
            await svc.get_state("demo", 1)

        monkeypatch.setattr(pm, "update_project", original_update)
        assert (await svc.get_state("demo", 1))["status"] == "pending_review"

    async def test_confirm_direct_call_confirms_migrated_content(self, tmp_path, set_video_request_facts):
        """The Agent / API may bypass get_state and call confirm directly: when the migration triggers inside confirm
        and clamps (lenient rule: clamp outside the enum + warning), confirm confirms and releases based on the
        migrated stored content.
        """
        set_video_request_facts(
            make_video_request_facts(
                route="reference_video",
                generation_type="i2v",
                supported_durations=(4, 8, 12),
                allowed_durations=(4, 8, 12),
            )
        )
        pm = _make_project(tmp_path, "drama", generation_mode="reference_video")
        svc = _service(pm)
        legacy = self._legacy_script_plan()
        legacy["units"][0]["duration_seconds"] = 90
        _write_rv_script_plan(pm, legacy)

        state = await svc.confirm("demo", 1)
        assert state["status"] == "confirmed"
        assert state["content"]["units"][0]["duration_seconds"] == 12

    async def test_confirmation_carry_uses_written_content_not_post_write_reread(
        self, tmp_path, monkeypatch, video_request_facts
    ):
        """After the migration writes back, carrying the confirmation fingerprint over must use the just-written
        content directly, not read the disk again - if a concurrent edit lands between the write-back and that read,
        it would read the concurrent content's fingerprint and wrongly carry the confirmation record over to
        unreviewed content.
        """
        pm = _make_project(tmp_path, "drama", generation_mode="reference_video")
        svc = _service(pm)
        legacy = self._legacy_script_plan()
        path = _write_rv_script_plan(pm, legacy)
        before = script_review.content_fingerprint(path)

        def _confirm_legacy(p: dict) -> None:
            script_review.apply_confirmation(p, 1, before, "2026-01-01T00:00:00Z")

        pm.update_project("demo", _confirm_legacy)

        concurrent_edit = self._legacy_script_plan()
        concurrent_edit["units"][0]["text"] = "并发编辑：紧随迁移写回落盘。"

        written: list[dict] = []
        original_write = script_review.atomic_write_json

        def _write_then_concurrent_edit(target_path, data):
            written.append(json.loads(json.dumps(data)))
            original_write(target_path, data)
            atomic_write_json(path, concurrent_edit)

        monkeypatch.setattr(script_review, "atomic_write_json", _write_then_concurrent_edit)

        await svc.get_state("demo", 1)

        migrated_fingerprint = script_review.content_fingerprint_of_data(written[0])
        concurrent_fingerprint = script_review.content_fingerprint_of_data(concurrent_edit)
        stored = script_review.stored_review(pm.load_project("demo"), 1)

        assert stored["confirmed_at"] == "2026-01-01T00:00:00Z"
        assert stored["fingerprint"] == migrated_fingerprint
        assert stored["fingerprint"] != concurrent_fingerprint

    async def test_migration_carries_confirmation_that_lands_after_project_snapshot_loaded(
        self, tmp_path, monkeypatch, video_request_facts
    ):
        """The project snapshot loaded by get_state before migration is not refreshed afterwards: if a confirmation
        happens after this snapshot was loaded and before the migration write-back completes, the decision to carry
        the confirmation must not rely on this stale snapshot - that would misjudge the fresh confirmation as
        "unconfirmed", skip the move, and lose it forever (the migration is idempotent; later retries cannot recover
        it).
        """
        pm = _make_project(tmp_path, "drama", generation_mode="reference_video")
        svc = _service(pm)
        legacy = self._legacy_script_plan()
        path = _write_rv_script_plan(pm, legacy)
        before = script_review.content_fingerprint(path)

        original_migrate = script_review.migrate_unit_durations

        def _migrate_with_concurrent_confirm(units, **kwargs):
            # Simulate another request's confirm() landing a confirmation after get_state loads the project snapshot and
            # before the migration completes.
            def _confirm_legacy(p: dict) -> None:
                script_review.apply_confirmation(p, 1, before, "2026-01-01T00:00:00Z")

            pm.update_project("demo", _confirm_legacy)
            return original_migrate(units, **kwargs)

        monkeypatch.setattr(script_review, "migrate_unit_durations", _migrate_with_concurrent_confirm)

        state = await svc.get_state("demo", 1)
        assert state["status"] == "confirmed"

    async def test_migration_does_not_confirm_an_unconfirmed_episode(self, tmp_path, video_request_facts):
        """When the fingerprint did not match to begin with (script_plan really changed), the confirmation record is
        not carried over and the episode is handled as pending review as usual.
        """
        pm = _make_project(tmp_path, "drama", generation_mode="reference_video")
        svc = _service(pm)
        _write_rv_script_plan(pm, self._legacy_script_plan())

        def _stale_confirm(p: dict) -> None:
            script_review.apply_confirmation(p, 1, "0" * 64, "2026-01-01T00:00:00Z")

        pm.update_project("demo", _stale_confirm)
        assert (await svc.get_state("demo", 1))["status"] == "pending_review"


class TestReferenceVideoPromptAuthoringEnforcement:
    async def test_confirm_tool_materializes_the_script_authoring_reads(self, tmp_path, video_request_facts):
        """Agent path: while the rv script_plan is unconfirmed there is no final script yet, so the authoring entry
        points to content review; the confirm_script_review tool generates the final script on confirmation, and the
        authoring entry is released.
        """
        pm = _make_project(tmp_path, "drama", generation_mode="reference_video")
        _write_rv_script_plan(pm, _rv_script_plan())
        project_path = pm.get_project_path("demo")

        ctx = ToolHarness(
            project_name="demo",
            data_root=tmp_path / "projects",
            pm=pm,
            config_resolver=cast(ConfigResolver, FakeConfigResolver()),
        )
        refused = await run_declared_tool(GENERATE_EPISODE_SCRIPT, ctx, {"episode_id": 1})
        assert refused.problem is not None
        assert "尚无正式脚本" in refused.problem.detail
        assert "内容确认" in refused.problem.detail

        result = await run_declared_tool(CONFIRM_SCRIPT_REVIEW, ctx, {"episode_id": 1})
        assert result.problem is None, result
        assert (project_path / "scripts" / "episode_1.json").exists()

        dry_run = await run_declared_tool(GENERATE_EPISODE_SCRIPT, ctx, {"episode_id": 1, "dry_run": True})
        assert dry_run.problem is None, dry_run


class TestApplicability:
    async def test_reference_video_applicable(self, tmp_path, video_request_facts):
        """reference_video (across content_mode) is under the gate; the script_plan variant is judged reference_video."""
        pm = _make_project(tmp_path, "drama", generation_mode="reference_video")
        project = pm.load_project("demo")
        assert script_review.script_plan_kind(project) == "reference_video"
        assert script_review.is_applicable(project) is True
        # No script_plan produced -> no_script_plan (distinct from ad's not_applicable).
        assert (await _service(pm).get_state("demo", 1))["status"] == "no_script_plan"

    async def test_ad_not_applicable(self, tmp_path):
        pm = ProjectManager(tmp_path / "projects")
        pm.create_project("addemo")
        pm.create_project_metadata("addemo", "Ad", "Anime", "ad")
        svc = _service(pm)
        assert script_review.script_plan_kind(svc.pm.load_project("addemo")) is None
        assert (await svc.get_state("addemo", 1))["status"] == "not_applicable"


class TestErrors:
    async def test_save_empty_dialogue_speaker_returns_structured_admission(self, tmp_path):
        pm = _make_project(tmp_path, "drama")
        svc = _service(pm)
        path = _write_script_plan(pm, "drama", _drama_script_plan())

        bad = _drama_script_plan()
        bad["scenes"][0]["utterances"][1] = {"kind": "dialogue", "speaker": None, "text": "无人"}
        with pytest.raises(ScriptReviewError) as exc:
            await svc.save_content("demo", 1, bad)
        assert exc.value.code == "speech_admission"
        assert exc.value.admission is not None
        assert exc.value.admission.unit_id == "E1S01"
        assert exc.value.admission.problems[0].code == "empty_speaker"
        assert exc.value.admission.problems[0].locations[0].path == ("utterances", 1, "speaker")
        assert json.loads(path.read_text(encoding="utf-8")) == _drama_script_plan()

    async def test_save_invalid_non_speech_content_rejected(self, tmp_path):
        pm = _make_project(tmp_path, "drama")
        svc = _service(pm)
        _write_script_plan(pm, "drama", _drama_script_plan())

        bad = _drama_script_plan()
        bad["scenes"][0]["duration_seconds"] = "invalid"
        with pytest.raises(ScriptReviewError) as exc:
            await svc.save_content("demo", 1, bad)
        assert exc.value.code == "invalid_content"

    async def test_confirm_without_script_plan_rejected(self, tmp_path):
        pm = _make_project(tmp_path, "drama")
        svc = _service(pm)
        with pytest.raises(ScriptReviewError) as exc:
            await svc.confirm("demo", 1)
        assert exc.value.code == "no_script_plan"

    async def test_confirm_marked_drama_candidate_returns_structured_admission(self, tmp_path):
        pm = _make_project(tmp_path, "drama")
        svc = _service(pm)
        candidate = _drama_script_plan()
        candidate["scenes"][0]["needs_replan"] = True
        _write_script_plan(pm, "drama", candidate)

        with pytest.raises(ScriptReviewError) as exc:
            await svc.confirm("demo", 1)

        assert exc.value.code == "speech_admission"
        assert exc.value.admission is not None
        assert exc.value.admission.unit_id == "E1S01"
        assert exc.value.admission.problems[0].code == "needs_replan"
        project = pm.load_project("demo")
        assert script_review.review_status(pm.get_project_path("demo"), project, 1) == "pending_review"

    async def test_save_not_applicable_rejected(self, tmp_path):
        pm = _make_project(tmp_path, "ad")
        svc = _service(pm)
        with pytest.raises(ScriptReviewError) as exc:
            await svc.save_content("demo", 1, _drama_script_plan())
        assert exc.value.code == "not_applicable"

    async def test_get_state_unregistered_episode_rejected(self, tmp_path):
        """Gate applies but the episode is not registered in project.json -> episode_not_found (not a false
        no_script_plan).
        """
        pm = _make_project(tmp_path, "drama")
        svc = _service(pm)
        with pytest.raises(ScriptReviewError) as exc:
            await svc.get_state("demo", 99)
        assert exc.value.code == "episode_not_found"

    async def test_save_unregistered_episode_writes_no_orphan(self, tmp_path):
        """Saving for an unregistered episode -> episode_not_found, and no orphan script_plan file drafts/episode_99 is
        written.
        """
        pm = _make_project(tmp_path, "drama")
        svc = _service(pm)
        with pytest.raises(ScriptReviewError) as exc:
            await svc.save_content("demo", 99, _drama_script_plan())
        assert exc.value.code == "episode_not_found"
        orphan = pm.get_project_path("demo") / "drafts" / "episode_99" / "script_plan_normalized_script.json"
        assert not orphan.exists()

    async def test_save_rechecks_episode_after_resolving_capabilities(self, tmp_path, monkeypatch):
        pm = _make_project(tmp_path, "drama")
        svc = _service(pm)

        async def delete_during_lookup(_project):
            await asyncio.to_thread(pm.update_project, "demo", lambda project: project.update(episodes=[]))

        monkeypatch.setattr(svc, "_resolve_supported_durations", delete_during_lookup)
        with pytest.raises(ScriptReviewError) as exc:
            await svc.save_content("demo", 1, _drama_script_plan())
        assert exc.value.code == "episode_not_found"
        path = pm.get_project_path("demo") / "drafts" / "episode_1" / "script_plan_normalized_script.json"
        assert not path.exists()

    async def test_save_with_stale_fingerprint_conflicts_reference_video(self, tmp_path, video_request_facts):
        """rv concurrent edits: the baseline fingerprint carried by the save differs from the current value on disk
        (another party saved meanwhile) -> conflict, nothing written or overwritten; retrying with the latest
        fingerprint (equivalent to after refresh and merge) is let through.
        """
        pm = _make_project(tmp_path, "drama", generation_mode="reference_video")
        svc = _service(pm)
        path = _write_rv_script_plan(pm, _rv_script_plan())
        stale = (await svc.get_state("demo", 1))["fingerprint"]

        # Another editor saves first (content changes -> fingerprint drifts)
        other = _rv_script_plan()
        other["units"][0]["text"] = "@[阿离] 转身离开。"
        await svc.save_content("demo", 1, other)
        before = path.read_text(encoding="utf-8")

        mine = _rv_script_plan()
        mine["units"][0]["text"] = "@[裴与] 下马。"
        with pytest.raises(ScriptReviewError) as exc:
            await svc.save_content("demo", 1, mine, stale)
        assert exc.value.code == "conflict"
        assert path.read_text(encoding="utf-8") == before

        fresh = (await svc.get_state("demo", 1))["fingerprint"]
        state = await svc.save_content("demo", 1, mine, fresh)
        assert state["status"] == "pending_review"
        assert json.loads(path.read_text(encoding="utf-8"))["units"][0]["text"] == "@[裴与] 下马。"

    async def test_save_with_stale_fingerprint_conflicts_drama(self, tmp_path):
        """drama/narration web saves are protected by the same baseline comparison: the same conflict error code."""
        pm = _make_project(tmp_path, "drama")
        svc = _service(pm)
        path = _write_script_plan(pm, "drama", _drama_script_plan())
        stale = (await svc.get_state("demo", 1))["fingerprint"]

        other = _drama_script_plan()
        other["title"] = "另一方改的标题"
        await svc.save_content("demo", 1, other)
        before = path.read_text(encoding="utf-8")

        with pytest.raises(ScriptReviewError) as exc:
            await svc.save_content("demo", 1, _drama_script_plan(), stale)
        assert exc.value.code == "conflict"
        assert path.read_text(encoding="utf-8") == before

    async def test_save_without_fingerprint_skips_baseline_check(self, tmp_path, video_request_facts):
        """Direct calls without a baseline fingerprint keep the original semantics: no comparison, written directly."""
        pm = _make_project(tmp_path, "drama", generation_mode="reference_video")
        svc = _service(pm)
        _write_rv_script_plan(pm, _rv_script_plan())
        other = _rv_script_plan()
        other["units"][0]["text"] = "@[阿离] 转身离开。"
        await svc.save_content("demo", 1, other)

        state = await svc.save_content("demo", 1, _rv_script_plan())
        assert state["status"] == "pending_review"

    async def test_confirm_corrupt_script_plan_rejected(self, tmp_path):
        """Corrupt script_plan file (invalid JSON, but content_fingerprint still yields a hash) -> confirmation refused
        by structural validation.
        """
        pm = _make_project(tmp_path, "drama")
        svc = _service(pm)
        path = _write_script_plan(pm, "drama", _drama_script_plan())
        path.write_bytes(b"\x00\x01 not json at all {")
        with pytest.raises(ScriptReviewError) as exc:
            await svc.confirm("demo", 1)
        assert exc.value.code == "invalid_content"


class TestScriptPlanWriteStore:
    def _project_path(self, tmp_path: Path) -> Path:
        pm = _make_project(tmp_path, "drama", generation_mode="reference_video")
        return pm.get_project_path("demo")

    def test_conflict_on_stale_baseline_keeps_file(self, tmp_path: Path):
        project_path = self._project_path(tmp_path)
        with script_review.script_plan_write_lock(project_path, 1):
            script_review.write_script_plan_locked(project_path, 1, {"units": [{"v": 1}]})
        stale = "0" * 64

        with (
            pytest.raises(script_review.ScriptPlanWriteConflict) as exc,
            script_review.script_plan_write_lock(project_path, 1),
        ):
            script_review.write_script_plan_locked(project_path, 1, {"units": [{"v": 2}]}, expected_fingerprint=stale)

        assert exc.value.expected == stale
        assert exc.value.actual == script_review.content_fingerprint_of_data({"units": [{"v": 1}]})
        assert exc.value.current_content == {"units": [{"v": 1}]}
        path = script_review.official_reference_script_plan_path(project_path, 1)
        assert json.loads(path.read_text(encoding="utf-8")) == {"units": [{"v": 1}]}

    def test_matching_baseline_and_none_baseline_write(self, tmp_path: Path):
        """Matching baseline passes; a ``None`` baseline means "the file did not exist when the baseline was taken",
        and the first write also passes.
        """
        project_path = self._project_path(tmp_path)
        with script_review.script_plan_write_lock(project_path, 1):
            script_review.write_script_plan_locked(project_path, 1, {"units": [{"v": 1}]}, expected_fingerprint=None)
        current = script_review.content_fingerprint(script_review.official_reference_script_plan_path(project_path, 1))
        with script_review.script_plan_write_lock(project_path, 1):
            script_review.write_script_plan_locked(project_path, 1, {"units": [{"v": 2}]}, expected_fingerprint=current)
        path = script_review.official_reference_script_plan_path(project_path, 1)
        assert json.loads(path.read_text(encoding="utf-8")) == {"units": [{"v": 2}]}

    def test_none_baseline_conflicts_when_file_appeared(self, tmp_path: Path):
        """Baseline None (no final file when the baseline was taken) but the file was written by another party before
        the write -> conflict, no overwrite.
        """
        project_path = self._project_path(tmp_path)
        with script_review.script_plan_write_lock(project_path, 1):
            script_review.write_script_plan_locked(project_path, 1, {"units": [{"v": 1}]})
        with (
            pytest.raises(script_review.ScriptPlanWriteConflict),
            script_review.script_plan_write_lock(project_path, 1),
        ):
            script_review.write_script_plan_locked(project_path, 1, {"units": [{"v": 2}]}, expected_fingerprint=None)

    def test_successful_noop_refreshes_active_manifest_claim(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        project_path = self._project_path(tmp_path)
        project_file = project_path / "project.json"
        project = json.loads(project_file.read_text(encoding="utf-8"))
        project["schema_version"] = CURRENT_PROJECT_SCHEMA_VERSION
        atomic_write_json(project_file, project)
        content = {"units": [{"v": 1}]}
        with script_review.script_plan_write_lock(project_path, 1):
            script_review.write_script_plan_locked(project_path, 1, content)

        registered: list[object] = []
        use_artifact_registration(monkeypatch, lambda _project_path, key: registered.append(key))

        with script_review.script_plan_write_lock(project_path, 1):
            assert script_review.write_script_plan_locked(project_path, 1, content) is False

        from lib.artifacts.artifact_manifest import ArtifactKey

        assert registered == [ArtifactKey.episode_script_plan(1)]

    def test_content_change_moves_project_activity_forward(self, tmp_path: Path):
        # The script plan is JSON; its modification time does not count as activity; the write exit does the
        # bookkeeping; writes with unchanged content do not count as activity.
        project_path = self._project_path(tmp_path)
        stale = datetime(2026, 3, 1, 8, 0, tzinfo=UTC)
        (project_path / ACTIVITY_FILENAME).write_text(stale.isoformat(), encoding="utf-8")

        with script_review.script_plan_write_lock(project_path, 1):
            script_review.write_script_plan_locked(project_path, 1, {"units": [{"v": 1}]})
        recorded = recorded_project_activity(project_path)
        assert recorded is not None
        assert recorded > stale

        (project_path / ACTIVITY_FILENAME).write_text(stale.isoformat(), encoding="utf-8")
        with script_review.script_plan_write_lock(project_path, 1):
            script_review.write_script_plan_locked(project_path, 1, {"units": [{"v": 1}]})
        assert recorded_project_activity(project_path) == stale

    def test_failed_commit_leaves_project_activity_unchanged(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        # A content change voids downstream drafts; the draft-clearing exit records within the transaction; when
        # registration fails and rolls back, the ledger returns to its original value too.
        project_path = self._project_path(tmp_path)
        with script_review.script_plan_write_lock(project_path, 1):
            script_review.write_script_plan_locked(project_path, 1, {"units": [{"v": 1}]})
        stale = datetime(2026, 3, 1, 8, 0, tzinfo=UTC)
        (project_path / ACTIVITY_FILENAME).write_text(stale.isoformat(), encoding="utf-8")

        def _fail(*_args: object) -> None:
            raise RuntimeError("registration failed")

        use_artifact_registration(monkeypatch, _fail)
        with (
            script_review.script_plan_write_lock(project_path, 1),
            pytest.raises(RuntimeError, match="registration failed"),
        ):
            script_review.write_script_plan_locked(project_path, 1, {"units": [{"v": 2}]})

        assert recorded_project_activity(project_path) == stale

    def test_failed_commit_keeps_activity_recorded_by_other_writers(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        # The ledger is project-global; writers such as drafts and memory do not go through the final file's lock:
        # a rollback must not erase their concurrent bookkeeping.
        project_path = self._project_path(tmp_path)
        with script_review.script_plan_write_lock(project_path, 1):
            script_review.write_script_plan_locked(project_path, 1, {"units": [{"v": 1}]})
        stale = datetime(2026, 3, 1, 8, 0, tzinfo=UTC)
        (project_path / ACTIVITY_FILENAME).write_text(stale.isoformat(), encoding="utf-8")

        def _other_writer_then_fail(*_args: object) -> None:
            record_project_activity(project_path)
            raise RuntimeError("registration failed")

        use_artifact_registration(monkeypatch, _other_writer_then_fail)
        with (
            script_review.script_plan_write_lock(project_path, 1),
            pytest.raises(RuntimeError, match="registration failed"),
        ):
            script_review.write_script_plan_locked(project_path, 1, {"units": [{"v": 2}]})

        recorded = recorded_project_activity(project_path)
        assert recorded is not None
        assert recorded > stale

    def test_deleting_the_script_plan_moves_project_activity_forward(self, tmp_path: Path):
        project_path = self._project_path(tmp_path)
        with script_review.script_plan_write_lock(project_path, 1):
            script_review.write_script_plan_locked(project_path, 1, {"units": [{"v": 1}]})
        stale = datetime(2026, 3, 1, 8, 0, tzinfo=UTC)
        (project_path / ACTIVITY_FILENAME).write_text(stale.isoformat(), encoding="utf-8")

        path = script_review.official_reference_script_plan_path(project_path, 1)
        assert script_review.delete_script_plan_file(project_path, 1, path) is True

        recorded = recorded_project_activity(project_path)
        assert recorded is not None
        assert recorded > stale


class TestPromptAuthoringEnforcement:
    async def test_pending_review_does_not_block_authoring_the_formal_script(self, tmp_path, video_request_facts):
        """Authoring only reads the final script: after a script_plan rerun not yet confirmed, the authoring entry is
        released as usual.
        """
        pm = _make_project(tmp_path, "narration")
        _write_script_plan(pm, "narration", _narration_script_plan())
        _write_script(pm, _narration_script({**_narration_script_segment("E1S01"), "pending_authoring": True}))
        pm.save_script(
            "demo",
            _narration_script({**_narration_script_segment("E1S01"), "pending_authoring": True}),
            "episode_1.json",
        )
        pm.update_project(
            "demo", lambda p: script_review.apply_confirmation(p, 1, "sha256-v1:" + "0" * 64, "2026-01-01T00:00:00Z")
        )
        project_path = pm.get_project_path("demo")
        assert script_review.review_status(project_path, pm.load_project("demo"), 1) == "pending_review"

        ctx = ToolHarness(
            project_name="demo",
            data_root=tmp_path / "projects",
            pm=pm,
            config_resolver=cast(ConfigResolver, FakeConfigResolver()),
        )
        result = await run_declared_tool(GENERATE_EPISODE_SCRIPT, ctx, {"episode_id": 1, "dry_run": True})

        assert isinstance(result.value, TextGenerationResult), result
        assert "DRY RUN" in result.value.message

    async def test_confirm_tool_unblocks_prompt_authoring(self, tmp_path, video_request_facts):
        """Agent path: after the confirm_script_review tool confirms, the gate releases (the existing
        script_plan->prompt_authoring flow is not broken).
        """
        pm = _make_project(tmp_path, "drama")
        _write_script_plan(pm, "drama", _admitted_drama_script_plan())
        project_path = pm.get_project_path("demo")
        assert script_review.review_status(project_path, pm.load_project("demo"), 1) == "pending_review"

        ctx = ToolHarness(
            project_name="demo",
            data_root=tmp_path / "projects",
            pm=pm,
            config_resolver=cast(ConfigResolver, FakeConfigResolver()),
        )
        result = await run_declared_tool(CONFIRM_SCRIPT_REVIEW, ctx, {"episode_id": 1})

        assert result.problem is None, result
        assert script_review.review_status(project_path, pm.load_project("demo"), 1) == "confirmed"

    async def test_confirm_tool_refusal_carries_the_same_loss_text_as_the_web_state(
        self, tmp_path, video_request_facts
    ):
        """The loss listing the Agent receives and the one the Web confirmation dialog reads are the same server-side
        text; the token is separately in params.
        """
        pm = _make_project(tmp_path, "narration")
        _write_script_plan(pm, "narration", _narration_script_plan())
        _write_script(
            pm,
            _narration_script(
                _narration_script_segment(
                    "E1S01",
                    end_frame_image="end_frames/scene_E1S01.png",
                    generated_assets={"narration_audio": "audio/segment_E1S01.wav", "grid_id": "grid_ab12"},
                )
            ),
        )
        web_overwrite = script_review.overwrite_with_text(
            (await _service(pm).get_state("demo", 1))["script_overwrite"], i18n_message
        )
        assert web_overwrite is not None
        ctx = ToolHarness(
            project_name="demo",
            data_root=tmp_path / "projects",
            pm=pm,
            config_resolver=cast(ConfigResolver, FakeConfigResolver()),
        )

        refused = await run_declared_tool(CONFIRM_SCRIPT_REVIEW, ctx, {"episode_id": 1})

        assert refused.problem is not None
        assert refused.problem.code == "script_overwrite_required"
        assert refused.problem.params == {"script_overwrite": web_overwrite}
        assert web_overwrite["text"] in refused.problem.detail
        for lost in ("配音 1 段", "尾帧 1 张", "宫格归属 1 处"):
            assert lost in web_overwrite["text"]

    async def test_confirm_tool_reports_the_video_request_facts_problem(self, tmp_path, set_video_request_facts):
        """Agent path: when video request facts cannot be resolved, the confirmation receipt carries the facts'
        problem code and params, not just an internal error category.
        """
        set_video_request_facts(
            VideoRequestFactsFailure(
                "video_supported_durations_incompatible",
                (("provider", "p"), ("model", "m"), ("resolution", "1080p"), ("capability", "i2v")),
            )
        )
        pm = _make_project(tmp_path, "drama")
        _write_script_plan(pm, "drama", _admitted_drama_script_plan())
        project_path = pm.get_project_path("demo")
        ctx = ToolHarness(
            project_name="demo",
            data_root=tmp_path / "projects",
            pm=pm,
            config_resolver=cast(ConfigResolver, FakeConfigResolver()),
        )

        result = await run_declared_tool(CONFIRM_SCRIPT_REVIEW, ctx, {"episode_id": 1})

        assert result.problem is not None
        text = result.problem.detail
        assert "video_supported_durations_incompatible" in text
        assert "resolution=1080p" in text
        assert script_review.review_status(project_path, pm.load_project("demo"), 1) == "pending_review"


class TestLegacyEnumeration:
    async def test_no_script_plan(self, tmp_path):
        pm = _make_project(tmp_path, "drama")
        assert (await _service(pm).get_state("demo", 1))["status"] == "no_script_plan"

    async def test_script_plan_no_prompt_authoring_no_review_pending(self, tmp_path):
        """First script_plan produced after the feature (no prompt_authoring, no confirmation) -> pending review,
        blocked.
        """
        pm = _make_project(tmp_path, "drama")
        _write_script_plan(pm, "drama", _drama_script_plan())
        assert (await _service(pm).get_state("demo", 1))["status"] == "pending_review"

    async def test_script_plan_prompt_authoring_no_review_pending(self, tmp_path):
        """script_plan + prompt_authoring produced, no confirmation record -> no way to tell whether the final script
        came from this plan, pending review.
        """
        pm = _make_project(tmp_path, "drama")
        _write_script_plan(pm, "drama", _drama_script_plan())
        _write_prompt_authoring(pm)
        project_path = pm.get_project_path("demo")
        assert (await _service(pm).get_state("demo", 1))["status"] == "pending_review"
        assert script_review.review_status(project_path, pm.load_project("demo"), 1) == "pending_review"

    async def test_script_plan_prompt_authoring_review_matching_confirmed(self, tmp_path, video_request_facts):
        pm = _make_project(tmp_path, "drama")
        _write_script_plan(pm, "drama", _admitted_drama_script_plan())
        _write_prompt_authoring(pm)
        await _confirm_over_existing_script(pm)
        assert (await _service(pm).get_state("demo", 1))["status"] == "confirmed"

    async def test_script_plan_prompt_authoring_review_mismatch_pending(self, tmp_path, video_request_facts):
        """script_plan rerun after confirmation (even with prompt_authoring present) -> pending review again; the
        fingerprint takes precedence over grandfather.
        """
        pm = _make_project(tmp_path, "drama")
        _write_script_plan(pm, "drama", _admitted_drama_script_plan())
        _write_prompt_authoring(pm)
        await _confirm_over_existing_script(pm)
        rerun = _admitted_drama_script_plan()
        rerun["scenes"][0]["source_text"] = "改写后的原文锚"
        _write_script_plan(pm, "drama", rerun)
        assert (await _service(pm).get_state("demo", 1))["status"] == "pending_review"


class TestOwnSourceEpisodes:
    async def test_unregistered_episode_file_is_not_an_episode(self, tmp_path):
        """An unregistered episode_N.txt in source/ is not added as an episode: reading the state reports
        episode_not_found and the ledger is untouched.
        """
        pm = _make_manual_split_project(tmp_path, "narration")
        _write_source_text(pm, "episode_1.txt", "裴与出征后的第二年。")

        with pytest.raises(ScriptReviewError) as exc:
            await _service(pm).get_state("demo", 1)

        assert exc.value.code == "episode_not_found"
        assert pm.load_project("demo")["episodes"] == []

    async def test_confirm_unblocks_prompt_authoring_for_an_own_source_episode(self, tmp_path, video_request_facts):
        """An episode registered one by one with its own source goes through the same content review exit."""
        pm = _make_manual_split_project(tmp_path, "drama")
        pm.add_character("demo", "阿离", "少女")
        assert register_project_sources(
            pm, "demo", own_episodes=(_admitted_drama_script_plan()["scenes"][0]["source_text"],)
        ) == [1]
        _write_script_plan(pm, "drama", _admitted_drama_script_plan())

        confirmed = await _service(pm).confirm("demo", 1)
        assert confirmed["status"] == "confirmed"

        project_path = pm.get_project_path("demo")
        assert script_review.review_status(project_path, pm.load_project("demo"), 1) == "confirmed"
        ep = script_review.find_episode(pm.load_project("demo"), 1)
        assert ep is not None
        assert ep["source_origin"] == "own"
        assert "source_range" not in ep
