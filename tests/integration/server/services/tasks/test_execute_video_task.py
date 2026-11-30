"""Tests for execute_video_task."""

import asyncio
import json
import re
import threading
from collections.abc import Mapping
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from arcreel_market_core.video_backend_contract import VideoCapabilities, VideoCapabilityError
from lib.artifacts.artifact_manifest import (
    ArtifactKey,
    ArtifactManifest,
    ProjectArtifactManifestAdapter,
)
from lib.backends.video_frame_slots import gate_video_request
from lib.generation.generation_queue import DispatchProviderChanged
from lib.generation.video_request_facts import (
    DEFAULT_PLANNED_DURATION_SECONDS,
    VideoRequestFactsError,
    VideoRequestFactsFailure,
)
from lib.speech.narration_delivery import (
    POST_PRODUCTION,
    USE_TTS,
    build_narration_audio_basis,
)
from lib.speech.speech_composition import admit_script_unit
from server.services.tasks import generation_tasks
from tests.factories import make_video_request_facts, wav_bytes
from tests.fakes import use_generation_context, use_project_manager, use_video_thumbnail_extractor, write_backend_output
from tests.integration.server.services.tasks.generation_tasks_support import (
    FakeGenerator,
    _FakePM,
    ad_pm,
    async_return,
    fake_resolve_ctx,
    persist_active_fake_project,
    prepare_files,
    register_stale_visual_claim,
    seed_current_storyboard,
)


class TestGenerationTasks:
    async def test_execute_video_task_rechecks_audio_switch_from_request_facts(self, monkeypatch, tmp_path):
        project_path = prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        seed_current_storyboard(fake_pm)
        fake_generator = FakeGenerator()
        facts = make_video_request_facts(
            provider_id="dashscope",
            model_id="wan2.7-i2v",
            requested_generate_audio=False,
            generate_audio=False,
            has_audio_track=True,
            audio_switch_controllable=False,
        )
        use_project_manager(monkeypatch, fake_pm)
        use_generation_context(monkeypatch, fake_resolve_ctx(fake_generator, video_request_facts=facts))

        with pytest.raises(ValueError, match="video_audio_switch_not_supported") as exc:
            await generation_tasks.execute_video_task(
                "demo",
                "E1S01",
                {"script_file": "episode_1.json", "prompt": {"action": "跑", "camera_motion": "Static"}},
            )

        assert exc.value.code == "video_audio_switch_not_supported"
        assert exc.value.params == {"provider": "dashscope", "model": "wan2.7-i2v"}
        assert fake_generator.video_calls == []

    async def test_execute_video_task_generates_thumbnail(self, monkeypatch, tmp_path):
        """After video generation, the first-frame thumbnail should be extracted automatically"""
        project_path = prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        seed_current_storyboard(fake_pm)
        fake_generator = FakeGenerator()

        thumbnail_path = project_path / "thumbnails" / "scene_E1S01.jpg"

        async def fake_extract(video_path, out_path):
            # In production an ffmpeg subprocess writes the thumbnail; the double writes to disk in a worker thread, not
            # occupying the event loop
            await write_backend_output(out_path, b"thumb")
            return out_path

        use_project_manager(monkeypatch, fake_pm)
        use_generation_context(monkeypatch, fake_resolve_ctx(fake_generator))
        use_video_thumbnail_extractor(monkeypatch, fake_extract)

        result = await generation_tasks.execute_video_task(
            "demo",
            "E1S01",
            {"script_file": "episode_1.json", "prompt": {"action": "跑", "camera_motion": "Static", "dialogue": []}},
        )

        assert result["resource_type"] == "videos"
        # Verify update_scene_asset was called with video_thumbnail
        asset_types = [call["asset_type"] for call in fake_pm.updated_assets]
        assert "video_thumbnail" in asset_types
        assert thumbnail_path.exists()

    async def test_execute_video_task_carries_backend_warnings_into_the_result(self, monkeypatch, tmp_path):
        """Backend hints at execution must land on the task result for users to see them - only ops can read the logs."""
        project_path = prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        seed_current_storyboard(fake_pm)
        warning = {"key": "comfyui_multiple_outputs", "params": {"count": 2, "filename": "final.mp4"}}

        class _WarningGenerator(FakeGenerator):
            async def generate_video_async(self, **kwargs):
                kwargs["warnings"].append(warning)
                return await super().generate_video_async(**kwargs)

        use_project_manager(monkeypatch, fake_pm)
        use_generation_context(monkeypatch, fake_resolve_ctx(_WarningGenerator()))
        use_video_thumbnail_extractor(monkeypatch, AsyncMock(return_value=False))

        result = await generation_tasks.execute_video_task(
            "demo",
            "E1S01",
            {"script_file": "episode_1.json", "prompt": {"action": "跑", "camera_motion": "Static", "dialogue": []}},
        )

        assert result["warnings"] == [warning]

    async def test_finalize_video_completes_when_cancelled_during_script_write(self, monkeypatch, tmp_path):
        """Cancellation landing on the script write-back in the video booking stage: after writing, finalization
        completes as usual and the result is returned; the cancellation no longer passes to the selection
        compensation.
        """
        project_path = prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        writing = threading.Event()
        release = threading.Event()
        original_update = fake_pm.update_scene_asset

        def _blocking_update(**kwargs):
            if kwargs["asset_type"] == "video_clip":
                writing.set()
                release.wait(5)
            return original_update(**kwargs)

        monkeypatch.setattr(fake_pm, "update_scene_asset", _blocking_update)
        use_project_manager(monkeypatch, fake_pm)
        use_video_thumbnail_extractor(monkeypatch, AsyncMock(return_value=False))
        task = asyncio.create_task(
            generation_tasks.finalize_video_task(
                project_name="demo",
                script_file="episode_1.json",
                project_path=project_path,
                resource_id="E1S01",
                version=2,
                video_uri="uri",
                generator=FakeGenerator(),
            )
        )
        try:
            assert await asyncio.to_thread(writing.wait, 5)
            task.cancel()
            await asyncio.sleep(0)
        finally:
            release.set()
        result = await task

        assert result["version"] == 2
        assert [update["asset_type"] for update in fake_pm.updated_assets] == ["video_clip", "video_uri"]

    async def test_storyboard_worker_materializes_current_request_and_checkpoints_staged_frames(
        self,
        monkeypatch,
        tmp_path,
    ):
        from lib.script.reference_video.execution_checkpoint import StoryboardSubmissionCheckpoint

        project_path = prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        seed_current_storyboard(fake_pm)
        item = fake_pm.script["segments"][0]
        item["novel_text"] = "旁白正文"
        current_prompt = {"action": "current action", "camera_motion": "Static", "dialogue": []}
        item["video_prompt"] = current_prompt
        item["duration_seconds"] = 8
        manifest = project_path / ".arcreel_artifacts.json"
        manifest_before = manifest.read_bytes()
        submitted: dict[str, Mapping[str, object]] = {}

        class _CheckpointingGenerator(FakeGenerator):
            async def generate_video_async(self, **kwargs):
                self.video_calls.append(kwargs)
                start_image = kwargs["start_image"]
                assert isinstance(start_image, Path)
                assert ".arcreel/tasks/task-storyboard/provider_media/" in start_image.as_posix()
                assert await asyncio.to_thread(start_image.read_bytes) == b"png"
                metadata = await kwargs["before_submit"]()
                assert metadata is not None
                submitted["metadata"] = metadata
                from lib.artifacts.version_manager import PaidVersionCommit

                kwargs["commit_formal_output"].outcome = PaidVersionCommit(version=2, selected=True)
                return project_path / "videos" / "scene_E1S01.mp4", 2, "ref", "uri"

        fake_generator = _CheckpointingGenerator()
        fake_queue = type("Queue", (), {})()
        fake_queue.persist_execution_checkpoint = AsyncMock()
        use_project_manager(monkeypatch, fake_pm)
        monkeypatch.setattr(generation_tasks, "get_generation_queue", lambda: fake_queue)
        use_generation_context(monkeypatch, fake_resolve_ctx(fake_generator, supported_durations=(4, 8, 12)))
        use_video_thumbnail_extractor(monkeypatch, async_return(None))

        await generation_tasks.execute_video_task(
            "demo",
            "E1S01",
            {
                "script_file": "stale.json",
                "prompt": {"action": "stale enqueue prompt"},
                "duration_seconds": 4,
                "video_provider_i2v": "stale/model",
            },
            script_file="episode_1.json",
            task_id="task-storyboard",
        )

        raw = fake_queue.persist_execution_checkpoint.await_args.args[1]
        checkpoint = StoryboardSubmissionCheckpoint.from_json(raw)
        call = fake_generator.video_calls[0]
        assert checkpoint.script_file == "episode_1.json"
        assert checkpoint.prompt == call["prompt"]
        assert "current action" in checkpoint.prompt
        assert "stale enqueue prompt" not in checkpoint.prompt
        assert checkpoint.duration_seconds == 8
        assert checkpoint.provider_id == "ark"
        assert [media.role for media in checkpoint.media] == ["start_image"]
        source = call["reference_sources"][str(call["start_image"])]
        assert source == project_path / checkpoint.media[0].source_locator
        assert await asyncio.to_thread(source.is_file)
        assert checkpoint.artifact_visual_basis is not None
        assert checkpoint.artifact_visual_basis.kind == "artifact-visual/video-storyboard"
        assert checkpoint.artifact_currency is not None
        assert submitted["metadata"]["artifact_video_currency"] == checkpoint.artifact_currency.to_dict()
        assert call["formal_output"] is True
        assert submitted["metadata"]["execution_request_digest"] == checkpoint.request_digest
        assert manifest.read_bytes() == manifest_before
        assert not (project_path / ".arcreel" / "tasks" / "task-storyboard" / "provider_media").exists()

    async def test_execute_video_task_lane_bucket_follows_project_route(self, monkeypatch, tmp_path):
        """Lane bucketing is evaluated by the project generation mode, the same rule as the submit entry."""
        project_path = prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        seed_current_storyboard(fake_pm)
        fake_generator = FakeGenerator()
        seen_lanes: list[dict] = []

        use_project_manager(monkeypatch, fake_pm)
        use_generation_context(monkeypatch, fake_resolve_ctx(fake_generator, seen_lane_requests=seen_lanes))

        payload = {
            "script_file": "episode_1.json",
            "prompt": {"action": "跑", "camera_motion": "Static", "dialogue": []},
        }
        fake_pm.project["generation_mode"] = "storyboard"
        await generation_tasks.execute_video_task("demo", "E1S01", payload)
        assert seen_lanes[-1]["video"].generation_type == "i2v"

        fake_pm.project["generation_mode"] = "reference_video"
        await generation_tasks.execute_video_task("demo", "E1S01", payload)
        assert seen_lanes[-1]["video"].generation_type == "r2v"

    async def test_execute_video_task_rejects_unsupported_duration(self, monkeypatch, tmp_path):
        """After the execution layer resolves the ProviderModel, an out-of-range duration is refused with a clear error."""
        project_path = prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        seed_current_storyboard(fake_pm)
        fake_generator = FakeGenerator()

        use_project_manager(monkeypatch, fake_pm)
        use_generation_context(monkeypatch, fake_resolve_ctx(fake_generator))

        with pytest.raises(VideoCapabilityError) as exc:
            await generation_tasks.execute_video_task(
                "demo",
                "E1S01",
                {
                    "script_file": "episode_1.json",
                    "prompt": {"action": "跑", "camera_motion": "Static", "dialogue": []},
                    "duration_seconds": 5,
                },
            )
        assert exc.value.code == "video_duration_not_supported"
        # An out-of-range duration is refused at start; the backend must never be called to generate.
        assert fake_generator.video_calls == []

    async def test_execute_video_task_rejects_duration_removed_by_current_resolution(self, monkeypatch, tmp_path):
        project_path = prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        seed_current_storyboard(fake_pm)
        fake_generator = FakeGenerator()
        facts = make_video_request_facts(
            resolution="1080p",
            supported_durations=(4, 6, 8),
            allowed_durations=(8,),
            excluded_durations=((6, "resolution"),),
        )
        use_project_manager(monkeypatch, fake_pm)
        use_generation_context(monkeypatch, fake_resolve_ctx(fake_generator, video_request_facts=facts))

        with pytest.raises(VideoCapabilityError) as exc:
            await generation_tasks.execute_video_task(
                "demo",
                "E1S01",
                {
                    "script_file": "episode_1.json",
                    "prompt": {"action": "跑", "camera_motion": "Static", "dialogue": []},
                    "duration_seconds": 6,
                },
            )
        assert exc.value.code == "video_duration_not_supported"
        assert fake_generator.video_calls == []

    async def test_execute_video_task_supported_duration_passes(self, monkeypatch, tmp_path):
        """A valid duration passes the guard and proceeds to backend generation normally."""
        project_path = prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        seed_current_storyboard(fake_pm)
        fake_generator = FakeGenerator()

        use_project_manager(monkeypatch, fake_pm)
        use_generation_context(monkeypatch, fake_resolve_ctx(fake_generator))
        use_video_thumbnail_extractor(monkeypatch, async_return(None))

        result = await generation_tasks.execute_video_task(
            "demo",
            "E1S01",
            {
                "script_file": "episode_1.json",
                "prompt": {"action": "跑", "camera_motion": "Static", "dialogue": []},
                "duration_seconds": 8,
            },
        )
        assert result["resource_type"] == "videos"
        assert fake_generator.video_calls[0]["duration_seconds"] == 8

    async def test_execute_video_task_refuses_a_script_outside_the_episode_ledger(self, monkeypatch, tmp_path):
        """Script identity recognizes only project.json's episodes ledger: unbound script files are always refused,
        without guessing the episode number.
        """
        project_path = prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        seed_current_storyboard(fake_pm)
        (project_path / "scripts" / "unbound_script.json").write_text(
            json.dumps(fake_pm.script, ensure_ascii=False),
            encoding="utf-8",
        )
        fake_generator = FakeGenerator()

        use_project_manager(monkeypatch, fake_pm)
        use_generation_context(monkeypatch, fake_resolve_ctx(fake_generator))
        use_video_thumbnail_extractor(monkeypatch, async_return(None))

        with pytest.raises(ValueError, match="is not bound to episode"):
            await generation_tasks.execute_video_task(
                "demo",
                "E1S01",
                {
                    "script_file": "unbound_script.json",
                    "prompt": {"action": "跑", "camera_motion": "Static", "dialogue": []},
                    "duration_seconds": 8,
                },
            )

        assert fake_generator.video_calls == []

    @pytest.mark.parametrize("narration_delivery", [USE_TTS, POST_PRODUCTION])
    async def test_execute_video_task_requests_planned_duration_regardless_of_narration_delivery(
        self, monkeypatch, tmp_path, narration_delivery
    ):
        """Video is requested by the script's planned duration, declaring only the video lane: neither the project's
        narration delivery mode nor existing longer narration audio changes the request.
        """
        project_path = prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        fake_pm.project["narration_delivery"] = narration_delivery
        seed_current_storyboard(fake_pm)
        item = fake_pm.script["segments"][0]
        item["duration_seconds"] = 4
        item["novel_text"] = "旁白。"
        item["video_prompt"] = {}
        item["generated_assets"]["narration_audio"] = "audio/segment_E1S01.wav"
        audio = project_path / "audio" / "segment_E1S01.wav"
        audio.parent.mkdir()
        audio.write_bytes(wav_bytes(7.5))
        preparation = admit_script_unit("segments", item).preparation
        ArtifactManifest(ProjectArtifactManifestAdapter(project_path)).register(
            ArtifactKey.episode_audio(1, "E1S01"),
            artifact_path="audio/segment_E1S01.wav",
            basis=build_narration_audio_basis(preparation),
        )
        fake_generator = FakeGenerator()
        seen_lane_requests: list[dict] = []
        use_project_manager(monkeypatch, fake_pm)
        use_generation_context(
            monkeypatch,
            fake_resolve_ctx(fake_generator, supported_durations=(4, 8, 12), seen_lane_requests=seen_lane_requests),
        )
        use_video_thumbnail_extractor(monkeypatch, async_return(None))

        await generation_tasks.execute_video_task(
            "demo",
            "E1S01",
            {"script_file": "episode_1.json", "prompt": {"action": "跑", "camera_motion": "Static", "dialogue": []}},
        )

        assert fake_generator.video_calls[0]["duration_seconds"] == 4
        assert [request["audio"] for request in seen_lane_requests] == [None]

    async def test_execute_video_task_blocks_on_unresolvable_request_facts(self, monkeypatch, tmp_path):
        """A config change while queued narrows the tiers to an empty set: blocked with the original problem code
        before submitting to the provider, without falling back to the unnarrowed full set.
        """
        project_path = prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        seed_current_storyboard(fake_pm)
        fake_generator = FakeGenerator()
        failure = VideoRequestFactsFailure(
            "video_supported_durations_incompatible",
            (("provider", "ark"), ("model", "seedance"), ("resolution", "1080p"), ("capability", "i2v")),
        )
        use_project_manager(monkeypatch, fake_pm)
        use_generation_context(monkeypatch, fake_resolve_ctx(fake_generator, video_request_facts=failure))

        with pytest.raises(DispatchProviderChanged):
            await generation_tasks.execute_video_task(
                "demo",
                "E1S01",
                {
                    "script_file": "episode_1.json",
                    "prompt": {"action": "跑", "camera_motion": "Static"},
                },
                claimed_provider_id="other",
            )

        with pytest.raises(VideoRequestFactsError) as exc:
            await generation_tasks.execute_video_task(
                "demo",
                "E1S01",
                {
                    "script_file": "episode_1.json",
                    "prompt": {"action": "跑", "camera_motion": "Static", "dialogue": []},
                },
            )

        assert exc.value.code == "video_supported_durations_incompatible"
        assert exc.value.params["resolution"] == "1080p"
        assert fake_generator.video_calls == []

    async def test_execute_video_task_storyboard_image_grid_filename_resolves(self, monkeypatch, tmp_path):
        """In grid projects storyboard_image points to scene_{id}_first.png (not the canonical file name); as long as it
        is registered in the artifact manifest and lies inside storyboards/, it resolves normally - unlike
        end_frame_image, the file name is not required to match the canonical path one to one here.
        """
        project_path = prepare_files(tmp_path)
        (project_path / "storyboards" / "scene_E1S01_first.png").write_bytes(b"png")
        fake_pm = _FakePM(project_path)
        fake_generator = FakeGenerator()
        fake_pm.script["segments"][0]["generated_assets"] = {"storyboard_image": "storyboards/scene_E1S01_first.png"}
        register_stale_visual_claim(
            project_path,
            ArtifactKey.episode_storyboard(1, "E1S01"),
            "storyboards/scene_E1S01_first.png",
        )

        use_project_manager(monkeypatch, fake_pm)
        use_generation_context(monkeypatch, fake_resolve_ctx(fake_generator))
        use_video_thumbnail_extractor(monkeypatch, async_return(None))

        await generation_tasks.execute_video_task(
            "demo",
            "E1S01",
            {"script_file": "episode_1.json", "prompt": {"action": "跑", "camera_motion": "Static", "dialogue": []}},
        )

        assert fake_generator.video_calls[0]["start_image"] == project_path / "storyboards" / "scene_E1S01_first.png"

    async def test_execute_video_task_missing_storyboard_image_fails_hard(self, monkeypatch, tmp_path):
        """When the file the storyboard_image field points to is missing, fail hard without calling backend generation."""
        project_path = prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        fake_generator = FakeGenerator()
        fake_pm.script["segments"][0]["generated_assets"] = {"storyboard_image": "storyboards/scene_missing.png"}

        use_project_manager(monkeypatch, fake_pm)
        use_generation_context(monkeypatch, fake_resolve_ctx(fake_generator))

        with pytest.raises(ValueError, match="storyboard not found"):
            await generation_tasks.execute_video_task(
                "demo",
                "E1S01",
                {
                    "script_file": "episode_1.json",
                    "prompt": {"action": "跑", "camera_motion": "Static", "dialogue": []},
                },
            )
        assert fake_generator.video_calls == []

    async def test_execute_video_task_schema8_requires_registered_storyboard(self, monkeypatch, tmp_path):
        """Schema 8 workers reject an existing storyboard whose Manifest claim is absent."""
        project_path = prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        fake_generator = FakeGenerator()
        fake_pm.script["segments"][0]["generated_assets"] = {"storyboard_image": "storyboards/scene_E1S01.png"}
        persist_active_fake_project(fake_pm)

        use_project_manager(monkeypatch, fake_pm)
        use_generation_context(monkeypatch, fake_resolve_ctx(fake_generator))

        with pytest.raises(ValueError, match="storyboard is not registered"):
            await generation_tasks.execute_video_task(
                "demo",
                "E1S01",
                {
                    "script_file": "episode_1.json",
                    "prompt": {"action": "跑", "camera_motion": "Static", "dialogue": []},
                },
            )
        assert fake_generator.video_calls == []

    async def test_execute_video_task_rechecks_storyboard_claim_after_staging_before_provider(
        self,
        monkeypatch,
        tmp_path,
    ):
        """A restore that drops the selected claim cannot race a paid video submission."""

        project_path = prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        item = fake_pm.script["segments"][0]
        item["novel_text"] = "旁白正文"
        item["video_prompt"] = {"action": "跑", "camera_motion": "Static", "dialogue": []}
        item["generated_assets"] = {"storyboard_image": "storyboards/scene_E1S01.png"}
        persist_active_fake_project(fake_pm)
        key = ArtifactKey.episode_storyboard(1, "E1S01")
        register_stale_visual_claim(project_path, key, "storyboards/scene_E1S01.png")

        provider_submissions: list[str] = []

        class _SubmittingGenerator(FakeGenerator):
            async def generate_video_async(self, **kwargs):
                await kwargs["before_submit"]()
                provider_submissions.append("submitted")
                raise AssertionError("provider submission must remain unreachable")

        fake_generator = _SubmittingGenerator()
        use_project_manager(monkeypatch, fake_pm)
        use_generation_context(monkeypatch, fake_resolve_ctx(fake_generator))

        original_stage = generation_tasks.stage_provider_media_for_task

        async def _drop_claim_after_staging(project_dir, task_id, inputs):
            staged = await original_stage(project_dir, task_id, inputs)
            # Simulate a concurrent claim withdrawal elsewhere: change the manifest in a worker thread, not occupying the
            # event loop
            await asyncio.to_thread(lambda: ProjectArtifactManifestAdapter(project_path).delete_entry(key))
            return staged

        monkeypatch.setattr(generation_tasks, "stage_provider_media_for_task", _drop_claim_after_staging)
        fake_queue = type("Queue", (), {})()
        fake_queue.persist_execution_checkpoint = AsyncMock()
        monkeypatch.setattr(generation_tasks, "get_generation_queue", lambda: fake_queue)

        with pytest.raises(ValueError, match="no longer registered"):
            await generation_tasks.execute_video_task(
                "demo",
                "E1S01",
                {"script_file": "episode_1.json"},
                task_id="task-storyboard-claim-race",
            )

        assert provider_submissions == []
        fake_queue.persist_execution_checkpoint.assert_not_awaited()
        assert not (project_path / ".arcreel" / "tasks" / "task-storyboard-claim-race" / "provider_media").exists()

    async def test_video_rejects_storyboard_replaced_after_staging_before_provider(
        self,
        monkeypatch,
        tmp_path,
    ):
        from lib.artifacts.artifact_activation import activate_artifact_target_state

        project_path = prepare_files(tmp_path)
        fake_pm = ad_pm(project_path, with_sheet=False)
        item = fake_pm.script["shots"][0]
        item["video_prompt"] = {"action": "跑", "camera_motion": "Static", "dialogue": []}
        item["generated_assets"] = {"storyboard_image": "storyboards/scene_E1S01.png"}
        fake_pm.project.update(
            {
                "generation_mode": "storyboard",
                "aspect_ratio": "9:16",
                "target_duration": 30,
                "episodes": [{"episode": 1, "script_file": "scripts/episode_1.json"}],
            }
        )
        fake_pm.script["episode"] = 1
        (project_path / "project.json").write_text(
            json.dumps(fake_pm.project, ensure_ascii=False),
            encoding="utf-8",
        )
        fake_pm.load_script("demo", "episode_1.json")
        assert activate_artifact_target_state(project_path, bump_schema=False) is True
        provider_submissions: list[str] = []

        class _SubmittingGenerator(FakeGenerator):
            async def generate_video_async(self, **kwargs):
                await kwargs["before_submit"]()
                provider_submissions.append("submitted")
                raise AssertionError("provider submission must remain unreachable")

        fake_generator = _SubmittingGenerator()
        use_project_manager(monkeypatch, fake_pm)
        use_generation_context(monkeypatch, fake_resolve_ctx(fake_generator))
        original_stage = generation_tasks.stage_provider_media_for_task

        def _replace_and_reactivate() -> None:
            (project_path / "storyboards" / "scene_E1S01.png").write_bytes(b"replacement")
            register_stale_visual_claim(
                project_path,
                ArtifactKey.episode_storyboard(1, "E1S01"),
                "storyboards/scene_E1S01.png",
            )
            assert ProjectArtifactManifestAdapter(project_path).get_entry(ArtifactKey.episode_script(1)) is not None
            assert (
                ProjectArtifactManifestAdapter(project_path).get_entry(ArtifactKey.episode_storyboard(1, "E1S01"))
                is not None
            )

        async def _stage_then_replace_and_reactivate(project_dir, task_id, inputs):
            staged = await original_stage(project_dir, task_id, inputs)
            # Simulate a concurrent shot replacement and reclaim elsewhere: change the disk in a worker thread, not
            # occupying the event loop
            await asyncio.to_thread(_replace_and_reactivate)
            return staged

        monkeypatch.setattr(generation_tasks, "stage_provider_media_for_task", _stage_then_replace_and_reactivate)
        fake_queue = type("Queue", (), {})()
        fake_queue.persist_execution_checkpoint = AsyncMock()
        monkeypatch.setattr(generation_tasks, "get_generation_queue", lambda: fake_queue)

        with pytest.raises(ValueError, match="changed while it was selected"):
            await generation_tasks.execute_video_task(
                "demo",
                "E1S01",
                {"script_file": "episode_1.json"},
                task_id="task-legacy-storyboard-race",
            )

        assert provider_submissions == []
        fake_queue.persist_execution_checkpoint.assert_not_awaited()
        assert not (project_path / ".arcreel" / "tasks" / "task-legacy-storyboard-race" / "provider_media").exists()

    async def test_execute_video_task_generated_assets_non_dict_is_refused(self, monkeypatch, tmp_path):
        """When the generated_assets container itself was corrupted by an external edit into a non-dict (e.g. list), the
        storyboard pointer cannot be read, so refuse as "no registered pointer" - no guessing a same-named file, no
        uncaught AttributeError.
        """
        from lib.script.storyboard_sequence import StoryboardImageBindingRequired

        project_path = prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        fake_generator = FakeGenerator()
        fake_pm.script["segments"][0]["generated_assets"] = ["bad"]

        use_project_manager(monkeypatch, fake_pm)
        use_generation_context(monkeypatch, fake_resolve_ctx(fake_generator))
        use_video_thumbnail_extractor(monkeypatch, async_return(None))

        with pytest.raises(StoryboardImageBindingRequired, match="storyboard binding missing"):
            await generation_tasks.execute_video_task(
                "demo",
                "E1S01",
                {
                    "script_file": "episode_1.json",
                    "prompt": {"action": "跑", "camera_motion": "Static", "dialogue": []},
                },
            )

        assert fake_generator.video_calls == []

    @pytest.mark.parametrize(
        ("storyboard_value", "expected_message"),
        [
            # Out-of-bounds and dirty data: collectively illegal paths
            # Absolute path: a bare `/` join discards the left operand entirely
            ("/etc/passwd", "invalid storyboard image path"),
            ("../../outside.png", "invalid storyboard image path"),
            # Dirty data (non-string) in the script JSON must fail readably, not with TypeError
            (123, "invalid storyboard image path"),
            # Falsy dirty data: a truthiness check must not treat it as "unset" and silently fall back to the default path
            (0, "invalid storyboard image path"),
            (False, "invalid storyboard image path"),
            ([], "invalid storyboard image path"),
            ({}, "invalid storyboard image path"),
            # Directory ownership: inside the project but not in storyboards/; the wording must differ from out-of-bounds
            # to help locate externally edited scripts
            ("storyboards/../end_frames/scene_E1S01.png", "must stay under storyboards/"),
            ("end_frames/scene_E1S01.png", "must stay under storyboards/"),
        ],
    )
    async def test_execute_video_task_storyboard_image_outside_dir_fails_hard(
        self, monkeypatch, tmp_path, storyboard_value, expected_message
    ):
        """The script is JSON on disk and the storyboard_image field is untrusted: out-of-bounds / bypassing the
        storyboards directory / dirty data all fail hard, never sending arbitrary server files in the video request
        upload to the provider.
        """
        project_path = prepare_files(tmp_path)
        (tmp_path / "outside.png").write_bytes(b"png")
        end_frame_dir = project_path / "end_frames"
        end_frame_dir.mkdir(parents=True, exist_ok=True)
        (end_frame_dir / "scene_E1S01.png").write_bytes(b"png")
        fake_pm = _FakePM(project_path)
        fake_generator = FakeGenerator()
        fake_pm.script["segments"][0]["generated_assets"] = {"storyboard_image": storyboard_value}

        use_project_manager(monkeypatch, fake_pm)
        use_generation_context(monkeypatch, fake_resolve_ctx(fake_generator))

        with pytest.raises(ValueError, match=re.escape(expected_message)):
            await generation_tasks.execute_video_task(
                "demo",
                "E1S01",
                {
                    "script_file": "episode_1.json",
                    "prompt": {"action": "跑", "camera_motion": "Static", "dialogue": []},
                },
            )
        assert fake_generator.video_calls == []

    async def test_execute_video_task_storyboard_image_absolute_path_inside_project_fails_hard(
        self, monkeypatch, tmp_path
    ):
        """storyboard_image being an absolute path inside the project's storyboards/ also fails hard: `os.path.join`
        discards the project root on an absolute path, and the bounds check only looks at whether the result is
        inside the project, so directory ownership alone cannot stop such values; absolute paths themselves must be
        refused explicitly.
        """
        project_path = prepare_files(tmp_path)
        (project_path / "storyboards" / "scene_E1S01.png").write_bytes(b"png")
        fake_pm = _FakePM(project_path)
        fake_generator = FakeGenerator()
        absolute_value = str(project_path / "storyboards" / "scene_E1S01.png")
        fake_pm.script["segments"][0]["generated_assets"] = {"storyboard_image": absolute_value}

        use_project_manager(monkeypatch, fake_pm)
        use_generation_context(monkeypatch, fake_resolve_ctx(fake_generator))

        with pytest.raises(ValueError, match="invalid storyboard image path"):
            await generation_tasks.execute_video_task(
                "demo",
                "E1S01",
                {
                    "script_file": "episode_1.json",
                    "prompt": {"action": "跑", "camera_motion": "Static", "dialogue": []},
                },
            )
        assert fake_generator.video_calls == []

    async def test_execute_video_task_storyboard_image_rooted_no_drive_path_fails_hard(self, monkeypatch, tmp_path):
        """storyboard_image being a rooted path without a drive letter (e.g. `\\Users\\...`) also fails hard:
        `Path.is_absolute()` returns False for such values when running natively on Windows, but `os.path.join`
        still discards the project root on a rooted path (keeping only the base's drive letter), so after
        normalizing to forward slashes a leading root separator must be checked separately.
        """
        project_path = prepare_files(tmp_path)
        (project_path / "storyboards" / "scene_E1S01.png").write_bytes(b"png")
        fake_pm = _FakePM(project_path)
        fake_generator = FakeGenerator()
        fake_pm.script["segments"][0]["generated_assets"] = {"storyboard_image": "\\Users\\Alice\\scene.png"}

        use_project_manager(monkeypatch, fake_pm)
        use_generation_context(monkeypatch, fake_resolve_ctx(fake_generator))

        with pytest.raises(ValueError, match="invalid storyboard image path"):
            await generation_tasks.execute_video_task(
                "demo",
                "E1S01",
                {
                    "script_file": "episode_1.json",
                    "prompt": {"action": "跑", "camera_motion": "Static", "dialogue": []},
                },
            )
        assert fake_generator.video_calls == []

    async def test_execute_video_task_storyboard_image_pointing_to_directory_fails_hard(self, monkeypatch, tmp_path):
        """storyboard_image pointing to an existing directory (not a file) inside storyboards/ fails hard: a directory
        also passes `exists()`; without explicitly requiring a file, the directory would be passed to the video
        backend as start_image and fail only at encoding with an unreadable reason.
        """
        project_path = prepare_files(tmp_path)
        (project_path / "storyboards" / "subdir").mkdir(parents=True)
        fake_pm = _FakePM(project_path)
        fake_generator = FakeGenerator()
        fake_pm.script["segments"][0]["generated_assets"] = {"storyboard_image": "storyboards/subdir"}

        use_project_manager(monkeypatch, fake_pm)
        use_generation_context(monkeypatch, fake_resolve_ctx(fake_generator))

        with pytest.raises(ValueError, match="storyboard not found"):
            await generation_tasks.execute_video_task(
                "demo",
                "E1S01",
                {
                    "script_file": "episode_1.json",
                    "prompt": {"action": "跑", "camera_motion": "Static", "dialogue": []},
                },
            )
        assert fake_generator.video_calls == []

    async def test_execute_video_task_end_frame_image_passed_to_generator(self, monkeypatch, tmp_path):
        """When a shot sets end_frame_image, the video generation request carries end_image; the snapshot path is a
        fixed in-project relative path built from the shot's persistent field.
        """
        project_path = prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        seed_current_storyboard(fake_pm)
        fake_generator = FakeGenerator()

        end_frame_dir = project_path / "end_frames"
        end_frame_dir.mkdir(parents=True, exist_ok=True)
        (end_frame_dir / "scene_E1S01.png").write_bytes(b"png")
        fake_pm.script["segments"][0]["end_frame_image"] = "end_frames/scene_E1S01.png"

        use_project_manager(monkeypatch, fake_pm)
        use_generation_context(monkeypatch, fake_resolve_ctx(fake_generator))
        use_video_thumbnail_extractor(monkeypatch, async_return(None))

        await generation_tasks.execute_video_task(
            "demo",
            "E1S01",
            {"script_file": "episode_1.json", "prompt": {"action": "跑", "camera_motion": "Static", "dialogue": []}},
        )

        assert fake_generator.video_calls[0]["end_image"] == end_frame_dir / "scene_E1S01.png"

    async def test_execute_video_task_end_frame_image_bare_filename_resolves_via_default_dir(
        self, monkeypatch, tmp_path
    ):
        """When the end frame field is a bare file name (no `end_frames/` prefix), resolve it by the validator side's
        data_validator._resolve_existing_path default_dir fallback rule - otherwise values that pass import
        validation (the validator retries bare file names with the directory) would fail hard at generation for no
        reason.
        """
        project_path = prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        seed_current_storyboard(fake_pm)
        fake_generator = FakeGenerator()

        end_frame_dir = project_path / "end_frames"
        end_frame_dir.mkdir(parents=True, exist_ok=True)
        (end_frame_dir / "scene_E1S01.png").write_bytes(b"png")
        fake_pm.script["segments"][0]["end_frame_image"] = "scene_E1S01.png"

        use_project_manager(monkeypatch, fake_pm)
        use_generation_context(monkeypatch, fake_resolve_ctx(fake_generator))
        use_video_thumbnail_extractor(monkeypatch, async_return(None))

        await generation_tasks.execute_video_task(
            "demo",
            "E1S01",
            {"script_file": "episode_1.json", "prompt": {"action": "跑", "camera_motion": "Static", "dialogue": []}},
        )

        assert fake_generator.video_calls[0]["end_image"] == end_frame_dir / "scene_E1S01.png"

    @pytest.mark.parametrize("missing", [True, False], ids=["field-absent", "empty-string"])
    async def test_execute_video_task_without_end_frame_image_passes_none(self, monkeypatch, tmp_path, missing):
        """Behavior unchanged for shots without an end frame: with the field missing or an explicit empty string,
        end_image is None.
        """
        project_path = prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        seed_current_storyboard(fake_pm)
        fake_generator = FakeGenerator()
        if not missing:
            fake_pm.script["segments"][0]["end_frame_image"] = ""

        use_project_manager(monkeypatch, fake_pm)
        use_generation_context(monkeypatch, fake_resolve_ctx(fake_generator))
        use_video_thumbnail_extractor(monkeypatch, async_return(None))

        await generation_tasks.execute_video_task(
            "demo",
            "E1S01",
            {"script_file": "episode_1.json", "prompt": {"action": "跑", "camera_motion": "Static", "dialogue": []}},
        )

        assert fake_generator.video_calls[0]["end_image"] is None

    async def test_execute_video_task_missing_end_frame_snapshot_fails_hard(self, monkeypatch, tmp_path):
        """When the snapshot file the end frame field points to is missing, fail hard without calling backend
        generation.
        """
        project_path = prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        seed_current_storyboard(fake_pm)
        fake_generator = FakeGenerator()
        fake_pm.script["segments"][0]["end_frame_image"] = "end_frames/scene_E1S01.png"

        use_project_manager(monkeypatch, fake_pm)
        use_generation_context(monkeypatch, fake_resolve_ctx(fake_generator))

        with pytest.raises(ValueError, match="end frame snapshot not found"):
            await generation_tasks.execute_video_task(
                "demo",
                "E1S01",
                {
                    "script_file": "episode_1.json",
                    "prompt": {"action": "跑", "camera_motion": "Static", "dialogue": []},
                },
            )
        assert fake_generator.video_calls == []

    @pytest.mark.parametrize(
        "end_frame_value",
        [
            # Absolute path: a bare `/` join discards the left operand entirely and reads a file outside the project
            "/etc/passwd",
            "../../outside.png",
            # Inside the project but bypassing the snapshot directory, equivalent to referencing the source image directly
            "end_frames/../storyboards/scene_E1S01.png",
            "storyboards/scene_E1S01.png",
            # Dirty data (non-string) in the script JSON must give a readable failure, not TypeError
            123,
            # Falsy dirty data: a truthiness check must not treat it as "unset" and silently skip the end frame
            0,
            False,
            [],
            {},
            # Inside the snapshot directory and the file exists, but it belongs to another shot - a cross-shot misreference
            "end_frames/scene_E1S02.png",
        ],
    )
    async def test_execute_video_task_end_frame_path_outside_snapshot_dir_fails_hard(
        self, monkeypatch, tmp_path, end_frame_value
    ):
        """The script is JSON on disk and the end frame field is untrusted: out-of-bounds / bypassing the end_frames
        snapshot directory / dirty data all fail hard, never sending arbitrary server files in the video request.
        The constraints match the write side end_frame.py and the validator side data_validator.
        """
        project_path = prepare_files(tmp_path)
        (tmp_path / "outside.png").write_bytes(b"png")
        end_frame_dir = project_path / "end_frames"
        end_frame_dir.mkdir(parents=True, exist_ok=True)
        # Another shot's snapshot, for the cross-shot misreference case
        (end_frame_dir / "scene_E1S02.png").write_bytes(b"png")
        fake_pm = _FakePM(project_path)
        seed_current_storyboard(fake_pm)
        fake_generator = FakeGenerator()
        fake_pm.script["segments"][0]["end_frame_image"] = end_frame_value

        use_project_manager(monkeypatch, fake_pm)
        use_generation_context(monkeypatch, fake_resolve_ctx(fake_generator))

        with pytest.raises(ValueError, match="invalid end frame snapshot path"):
            await generation_tasks.execute_video_task(
                "demo",
                "E1S01",
                {
                    "script_file": "episode_1.json",
                    "prompt": {"action": "跑", "camera_motion": "Static", "dialogue": []},
                },
            )
        assert fake_generator.video_calls == []

    async def test_execute_video_task_end_frame_canonical_path_symlink_fails_hard(self, monkeypatch, tmp_path):
        """The end frame field value is exactly the current shot's canonical relative path, but that location on disk
        was replaced by a symlink pointing elsewhere (another shot's snapshot): try_safe_join / safe_join both expand
        symlinks and resolve both sides to the same real target, so path equality alone cannot stop "right path
        string, swapped disk object"; it must be refused explicitly.
        """
        project_path = prepare_files(tmp_path)
        end_frame_dir = project_path / "end_frames"
        end_frame_dir.mkdir(parents=True, exist_ok=True)
        (end_frame_dir / "scene_E1S02.png").write_bytes(b"png")
        (end_frame_dir / "scene_E1S01.png").symlink_to(end_frame_dir / "scene_E1S02.png")
        fake_pm = _FakePM(project_path)
        seed_current_storyboard(fake_pm)
        fake_generator = FakeGenerator()
        fake_pm.script["segments"][0]["end_frame_image"] = "end_frames/scene_E1S01.png"

        use_project_manager(monkeypatch, fake_pm)
        use_generation_context(monkeypatch, fake_resolve_ctx(fake_generator))

        with pytest.raises(ValueError, match="invalid end frame snapshot path"):
            await generation_tasks.execute_video_task(
                "demo",
                "E1S01",
                {
                    "script_file": "episode_1.json",
                    "prompt": {"action": "跑", "camera_motion": "Static", "dialogue": []},
                },
            )
        assert fake_generator.video_calls == []

    async def test_execute_video_task_end_frame_parent_dir_symlink_fails_hard(self, monkeypatch, tmp_path):
        """Symlink swaps do not only happen at the file name level: when the `end_frames/` directory itself is replaced
        by a symlink to another directory in the project, the final file name matches and both sides are equal after
        realpath expansion, so checking only the file name segment cannot stop it - every component of the canonical
        path (including parent directories) must be checked segment by segment.
        """
        project_path = prepare_files(tmp_path)
        real_dir = project_path / "storyboards_end_frames_swap"
        real_dir.mkdir(parents=True, exist_ok=True)
        (real_dir / "scene_E1S01.png").write_bytes(b"png")
        (project_path / "end_frames").symlink_to(real_dir)
        fake_pm = _FakePM(project_path)
        seed_current_storyboard(fake_pm)
        fake_generator = FakeGenerator()
        fake_pm.script["segments"][0]["end_frame_image"] = "end_frames/scene_E1S01.png"

        use_project_manager(monkeypatch, fake_pm)
        use_generation_context(monkeypatch, fake_resolve_ctx(fake_generator))

        with pytest.raises(ValueError, match="invalid end frame snapshot path"):
            await generation_tasks.execute_video_task(
                "demo",
                "E1S01",
                {
                    "script_file": "episode_1.json",
                    "prompt": {"action": "跑", "camera_motion": "Static", "dialogue": []},
                },
            )
        assert fake_generator.video_calls == []

    async def test_execute_video_task_end_frame_parent_dir_junction_fails_hard(self, monkeypatch, tmp_path):
        """On native Windows a directory junction is a reparse point type separate from symlinks, which
        `Path.is_symlink()` does not detect; when `end_frames/` is junctioned to another directory in the project it
        must be stopped separately via `is_junction()`. Non-Windows platforms cannot really create junctions, so
        here `Path.is_junction()` is monkeypatched to simulate that state, verifying that the per-segment check
        actually calls it rather than only checking symlinks.
        """
        project_path = prepare_files(tmp_path)
        real_dir = project_path / "storyboards_end_frames_swap"
        real_dir.mkdir(parents=True, exist_ok=True)
        (real_dir / "scene_E1S01.png").write_bytes(b"png")
        end_frames_dir = project_path / "end_frames"
        end_frames_dir.mkdir(parents=True, exist_ok=True)
        (end_frames_dir / "scene_E1S01.png").write_bytes(b"png")
        fake_pm = _FakePM(project_path)
        seed_current_storyboard(fake_pm)
        fake_generator = FakeGenerator()
        fake_pm.script["segments"][0]["end_frame_image"] = "end_frames/scene_E1S01.png"

        use_project_manager(monkeypatch, fake_pm)
        use_generation_context(monkeypatch, fake_resolve_ctx(fake_generator))
        monkeypatch.setattr(Path, "is_junction", lambda self: self == end_frames_dir)

        with pytest.raises(ValueError, match="invalid end frame snapshot path"):
            await generation_tasks.execute_video_task(
                "demo",
                "E1S01",
                {
                    "script_file": "episode_1.json",
                    "prompt": {"action": "跑", "camera_motion": "Static", "dialogue": []},
                },
            )
        assert fake_generator.video_calls == []

    async def test_execute_video_task_end_frame_capability_unsupported_propagates(self, monkeypatch, tmp_path):
        """When the backend does not support the end frame capability, fail hard; no downgrade to a reference image,
        no silently dropped frame.

        The double replaces only the provider call; the capability decision is left to production code
        gate_video_request running on real values (caps last_frame=False) - otherwise the double would raise on its
        own conditions, testing the double rather than whether the wiring really reaches the gating. The branches of
        capability combinations are in tests/test_video_frame_slots.py.
        """
        project_path = prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        seed_current_storyboard(fake_pm)
        fake_generator = FakeGenerator()

        end_frame_dir = project_path / "end_frames"
        end_frame_dir.mkdir(parents=True, exist_ok=True)
        (end_frame_dir / "scene_E1S01.png").write_bytes(b"png")
        fake_pm.script["segments"][0]["end_frame_image"] = "end_frames/scene_E1S01.png"

        async def _plan_with_real_gating(**kwargs):
            fake_generator.video_calls.append(kwargs)
            gate_video_request(
                caps=VideoCapabilities(first_frame=True, last_frame=False),
                provider="ark",
                model="seedance",
                end_image=kwargs.get("end_image"),
            )
            raise AssertionError("gate_video_request 应在 end_image 非空且 caps.last_frame 为假时硬失败")

        fake_generator.generate_video_async = _plan_with_real_gating

        use_project_manager(monkeypatch, fake_pm)
        use_generation_context(monkeypatch, fake_resolve_ctx(fake_generator))

        with pytest.raises(VideoCapabilityError) as exc:
            await generation_tasks.execute_video_task(
                "demo",
                "E1S01",
                {
                    "script_file": "episode_1.json",
                    "prompt": {"action": "跑", "camera_motion": "Static", "dialogue": []},
                },
            )
        assert exc.value.code == "video_last_frame_unsupported"

    async def test_execute_video_task_reuses_end_frame_on_regeneration(self, monkeypatch, tmp_path):
        """Video regeneration reuses the end frame automatically with no extra action: the field is a persistent shot
        attribute, reloaded from the script on every run.
        """
        project_path = prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        seed_current_storyboard(fake_pm)
        fake_generator = FakeGenerator()

        end_frame_dir = project_path / "end_frames"
        end_frame_dir.mkdir(parents=True, exist_ok=True)
        (end_frame_dir / "scene_E1S01.png").write_bytes(b"png")
        fake_pm.script["segments"][0]["end_frame_image"] = "end_frames/scene_E1S01.png"

        use_project_manager(monkeypatch, fake_pm)
        use_generation_context(monkeypatch, fake_resolve_ctx(fake_generator))
        use_video_thumbnail_extractor(monkeypatch, async_return(None))

        for _ in range(2):
            await generation_tasks.execute_video_task(
                "demo",
                "E1S01",
                {
                    "script_file": "episode_1.json",
                    "prompt": {"action": "跑", "camera_motion": "Static", "dialogue": []},
                },
            )

        assert len(fake_generator.video_calls) == 2
        for call in fake_generator.video_calls:
            assert call["end_image"] == end_frame_dir / "scene_E1S01.png"

    async def test_execute_video_task_drama_dialogue_from_utterances(self, monkeypatch, tmp_path):
        """drama lip-sync dialogue comes from shot-level dialogue-kind utterances (overriding
        video_prompt.dialogue, which the payload no longer carries); voiceover-kind does not go into the video YAML.
        """
        project_path = prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        fake_generator = FakeGenerator()

        # Switch to a drama script: E1S01 carries ordered utterances (voiceover first, dialogue after)
        fake_pm.script = {
            "episode": 1,
            "content_mode": "drama",
            "scenes": [
                {
                    "scene_id": "E1S01",
                    "duration_seconds": 8,
                    "segment_break": False,
                    "characters_in_scene": ["王"],
                    "scenes": [],
                    "props": [],
                    "image_prompt": "首镜头",
                    "video_prompt": {"action": "起身", "camera_motion": "Static", "ambiance_audio": "风声"},
                    "utterances": [
                        {"kind": "voiceover", "speaker": None, "text": "那是命运的开端。"},
                        {"kind": "dialogue", "speaker": "王", "text": "你来了。"},
                    ],
                }
            ],
        }
        seed_current_storyboard(fake_pm)

        use_project_manager(monkeypatch, fake_pm)
        use_generation_context(monkeypatch, fake_resolve_ctx(fake_generator))
        use_video_thumbnail_extractor(monkeypatch, async_return(None))

        # The payload's video_prompt has no dialogue (new drama structure)
        await generation_tasks.execute_video_task(
            "demo",
            "E1S01",
            {
                "script_file": "episode_1.json",
                "prompt": {"action": "起身", "camera_motion": "Static", "ambiance_audio": "风声"},
                "duration_seconds": 8,
            },
        )

        prompt_yaml = fake_generator.video_calls[0]["prompt"]
        # dialogue-kind lines and speakers go into the YAML; voiceover-kind does not go into the video prompt
        assert "你来了。" in prompt_yaml
        assert "王" in prompt_yaml
        assert "那是命运的开端。" not in prompt_yaml

    def _drama_script(self):
        return {
            "episode": 1,
            "content_mode": "drama",
            "scenes": [
                {
                    "scene_id": "E1S01",
                    "duration_seconds": 8,
                    "segment_break": False,
                    "characters_in_scene": ["王"],
                    "scenes": [],
                    "props": [],
                    "image_prompt": "首镜头",
                    "video_prompt": {"action": "起身", "camera_motion": "Static", "ambiance_audio": "风声"},
                    "utterances": [
                        {"kind": "dialogue", "speaker": "王", "text": "你来了。"},
                    ],
                }
            ],
        }

    def _legacy_drama_script(self):
        """An existing drama script from before the utterances migration: scenes have no utterances, and dialogue is
        still in video_prompt.dialogue.
        """
        script = self._drama_script()
        del script["scenes"][0]["utterances"]
        return script

    async def test_execute_video_task_injects_voice_profiles_for_audible_model(self, monkeypatch, tmp_path):
        """Audible models (voice_consistency != none): the non-empty voice_style of character assets matched by
        dialogue speakers is mechanically derived into the Voice_Profiles header declaration section.
        """
        project_path = prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        fake_pm.project["characters"]["王"] = {"voice_style": "低沉沙哑"}
        fake_generator = FakeGenerator()
        fake_pm.script = self._drama_script()
        seed_current_storyboard(fake_pm)

        use_project_manager(monkeypatch, fake_pm)
        use_generation_context(monkeypatch, fake_resolve_ctx(fake_generator, voice_consistency="soft"))
        use_video_thumbnail_extractor(monkeypatch, async_return(None))

        await generation_tasks.execute_video_task(
            "demo",
            "E1S01",
            {
                "script_file": "episode_1.json",
                "prompt": {"action": "起身", "camera_motion": "Static", "ambiance_audio": "风声"},
                "duration_seconds": 8,
            },
        )

        prompt_yaml = fake_generator.video_calls[0]["prompt"]
        assert "Voice_Profiles" in prompt_yaml
        assert "低沉沙哑" in prompt_yaml
        # The header declaration section must appear before Action
        assert prompt_yaml.index("Voice_Profiles") < prompt_yaml.index("Action")

    async def test_execute_video_task_skips_voice_profiles_for_silent_model(self, monkeypatch, tmp_path):
        """Class C (truly silent, voice_consistency == none) models get no Voice_Profiles injected."""
        project_path = prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        fake_pm.project["characters"]["王"] = {"voice_style": "低沉沙哑"}
        fake_generator = FakeGenerator()
        fake_pm.script = self._drama_script()
        seed_current_storyboard(fake_pm)

        use_project_manager(monkeypatch, fake_pm)
        use_generation_context(monkeypatch, fake_resolve_ctx(fake_generator, voice_consistency="none"))
        use_video_thumbnail_extractor(monkeypatch, async_return(None))

        await generation_tasks.execute_video_task(
            "demo",
            "E1S01",
            {
                "script_file": "episode_1.json",
                "prompt": {"action": "起身", "camera_motion": "Static", "ambiance_audio": "风声"},
                "duration_seconds": 8,
            },
        )

        prompt_yaml = fake_generator.video_calls[0]["prompt"]
        assert "Voice_Profiles" not in prompt_yaml
        assert "低沉沙哑" not in prompt_yaml
        # Dialogue is not omitted along with voice style: in a silent final cut the dialogue text is sent as usual,
        # and the provider can use it as a lip-sync reference
        assert "你来了。" in prompt_yaml

    async def test_execute_video_task_skips_voice_profiles_when_episode_audio_disabled(self, monkeypatch, tmp_path):
        """Episode audio disabled (requested_generate_audio=False): no Voice_Profiles injected even if the model has an
        audio track, same as class C truly silent models.
        """
        project_path = prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        fake_pm.project["characters"]["王"] = {"voice_style": "低沉沙哑"}
        fake_generator = FakeGenerator()
        fake_pm.script = self._drama_script()
        seed_current_storyboard(fake_pm)

        use_project_manager(monkeypatch, fake_pm)
        use_generation_context(
            monkeypatch, fake_resolve_ctx(fake_generator, voice_consistency="soft", requested_generate_audio=False)
        )
        use_video_thumbnail_extractor(monkeypatch, async_return(None))

        await generation_tasks.execute_video_task(
            "demo",
            "E1S01",
            {
                "script_file": "episode_1.json",
                "prompt": {"action": "起身", "camera_motion": "Static", "ambiance_audio": "风声"},
                "duration_seconds": 8,
            },
        )

        prompt_yaml = fake_generator.video_calls[0]["prompt"]
        assert "Voice_Profiles" not in prompt_yaml
        assert "低沉沙哑" not in prompt_yaml
        # Dialogue unchanged word for word, same as the class C truly silent path
        assert "你来了。" in prompt_yaml

    async def test_execute_video_task_strips_caller_supplied_voice_profiles_for_non_drama(self, monkeypatch, tmp_path):
        """voice_profiles supplied in the request body for narration/ad (items without an utterances field) are always
        stripped: the only source of that declaration section is build_drama_video_prompt's mechanical derivation;
        callers must not inject it and bypass the class C (truly silent) gate.
        """
        project_path = prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        seed_current_storyboard(fake_pm)
        fake_generator = FakeGenerator()

        use_project_manager(monkeypatch, fake_pm)
        use_generation_context(monkeypatch, fake_resolve_ctx(fake_generator))
        use_video_thumbnail_extractor(monkeypatch, async_return(None))

        await generation_tasks.execute_video_task(
            "demo",
            "E1S01",
            {
                "script_file": "episode_1.json",
                "prompt": {
                    "action": "起身",
                    "camera_motion": "Static",
                    "ambiance_audio": "风声",
                    "voice_profiles": [{"Speaker": "赝品", "Voice_Style": "越权"}],
                },
            },
        )

        prompt_yaml = fake_generator.video_calls[0]["prompt"]
        assert "Voice_Profiles" not in prompt_yaml
        assert "越权" not in prompt_yaml

    async def test_execute_video_task_injects_voice_profiles_from_legacy_dialogue(self, monkeypatch, tmp_path):
        """Existing drama scripts from before the utterances migration (scenes without an utterances field, dialogue
        still in video_prompt.dialogue): load_script reads the raw JSON from disk without the pydantic migration,
        so Voice_Profiles is derived via the legacy exit instead, not silently lost for missing utterances.
        """
        project_path = prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        fake_pm.project["characters"]["王"] = {"voice_style": "低沉沙哑"}
        fake_generator = FakeGenerator()
        fake_pm.script = self._legacy_drama_script()
        seed_current_storyboard(fake_pm)

        use_project_manager(monkeypatch, fake_pm)
        use_generation_context(monkeypatch, fake_resolve_ctx(fake_generator, voice_consistency="soft"))
        use_video_thumbnail_extractor(monkeypatch, async_return(None))

        await generation_tasks.execute_video_task(
            "demo",
            "E1S01",
            {
                "script_file": "episode_1.json",
                "prompt": {
                    "action": "起身",
                    "camera_motion": "Static",
                    "ambiance_audio": "风声",
                    "dialogue": [{"speaker": "王", "line": "你来了。"}],
                },
                "duration_seconds": 8,
            },
        )

        prompt_yaml = fake_generator.video_calls[0]["prompt"]
        assert "Voice_Profiles" in prompt_yaml
        assert "低沉沙哑" in prompt_yaml
        assert "你来了。" in prompt_yaml

    async def test_execute_video_task_skips_voice_profiles_from_legacy_dialogue_when_silent(
        self, monkeypatch, tmp_path
    ):
        """The legacy dialogue exit also goes through the silent gate: with episode audio disabled no Voice_Profiles
        is injected, and dialogue is sent as usual.
        """
        project_path = prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        fake_pm.project["characters"]["王"] = {"voice_style": "低沉沙哑"}
        fake_generator = FakeGenerator()
        fake_pm.script = self._legacy_drama_script()
        seed_current_storyboard(fake_pm)

        use_project_manager(monkeypatch, fake_pm)
        use_generation_context(
            monkeypatch, fake_resolve_ctx(fake_generator, voice_consistency="soft", requested_generate_audio=False)
        )
        use_video_thumbnail_extractor(monkeypatch, async_return(None))

        await generation_tasks.execute_video_task(
            "demo",
            "E1S01",
            {
                "script_file": "episode_1.json",
                "prompt": {
                    "action": "起身",
                    "camera_motion": "Static",
                    "ambiance_audio": "风声",
                    "dialogue": [{"speaker": "王", "line": "你来了。"}],
                },
                "duration_seconds": 8,
            },
        )

        prompt_yaml = fake_generator.video_calls[0]["prompt"]
        assert "Voice_Profiles" not in prompt_yaml
        assert "低沉沙哑" not in prompt_yaml
        assert "你来了。" in prompt_yaml

    async def test_execute_video_task_content_mode_falls_back_to_project_when_episode_omits_it(
        self, monkeypatch, tmp_path
    ):
        """When an existing episode script omits the top-level content_mode, fall back to project.json's content_mode
        (matching the established rule already validated by lib.project.data_validator), so a missing fallback does
        not misjudge it as narration and silently skip dialogue rebuilding and Voice_Profiles injection.
        """
        project_path = prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        fake_pm.project["content_mode"] = "drama"
        fake_pm.project["characters"]["王"] = {"voice_style": "低沉沙哑"}
        fake_generator = FakeGenerator()
        fake_pm.script = {
            "episode": 1,
            # No top-level content_mode: existing episodes omit the field, and the source of truth falls back to
            # project.json.
            "scenes": [
                {
                    "scene_id": "E1S01",
                    "duration_seconds": 8,
                    "segment_break": False,
                    "characters_in_scene": ["王"],
                    "scenes": [],
                    "props": [],
                    "image_prompt": "首镜头",
                    "video_prompt": {"action": "起身", "camera_motion": "Static", "ambiance_audio": "风声"},
                    "utterances": [
                        {"kind": "dialogue", "speaker": "王", "text": "你来了。"},
                    ],
                }
            ],
        }
        seed_current_storyboard(fake_pm)

        use_project_manager(monkeypatch, fake_pm)
        use_generation_context(monkeypatch, fake_resolve_ctx(fake_generator, voice_consistency="soft"))
        use_video_thumbnail_extractor(monkeypatch, async_return(None))

        await generation_tasks.execute_video_task(
            "demo",
            "E1S01",
            {
                "script_file": "episode_1.json",
                "prompt": {"action": "起身", "camera_motion": "Static", "ambiance_audio": "风声"},
                "duration_seconds": 8,
            },
        )

        prompt_yaml = fake_generator.video_calls[0]["prompt"]
        assert "Voice_Profiles" in prompt_yaml
        assert "低沉沙哑" in prompt_yaml
        assert "你来了。" in prompt_yaml

    async def test_execute_video_task_default_duration_from_caps(self, monkeypatch, tmp_path):
        """Without an explicit duration, the default is settled by caps (supported_durations[0]) and is necessarily
        valid.
        """
        project_path = prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        seed_current_storyboard(fake_pm)
        fake_generator = FakeGenerator()

        use_project_manager(monkeypatch, fake_pm)
        use_generation_context(monkeypatch, fake_resolve_ctx(fake_generator, supported_durations=(6, 10)))
        use_video_thumbnail_extractor(monkeypatch, async_return(None))
        # Also blank the project default duration, forcing the caps default.
        fake_pm.project.pop("default_duration", None)

        result = await generation_tasks.execute_video_task(
            "demo",
            "E1S01",
            {"script_file": "episode_1.json", "prompt": {"action": "跑", "camera_motion": "Static", "dialogue": []}},
        )
        assert result["resource_type"] == "videos"
        assert fake_generator.video_calls[0]["duration_seconds"] == 6

    async def test_execute_video_task_default_duration_on_endpoint_fixed_uses_planning_basis(
        self, monkeypatch, tmp_path
    ):
        """When the duration is fixed by the endpoint and neither the unit nor the project sets one, the requested
        seconds take the shared default planning duration.
        """
        project_path = prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        seed_current_storyboard(fake_pm)
        fake_generator = FakeGenerator()

        use_project_manager(monkeypatch, fake_pm)
        use_generation_context(
            monkeypatch, fake_resolve_ctx(fake_generator, supported_durations=(), duration_endpoint_fixed=True)
        )
        use_video_thumbnail_extractor(monkeypatch, async_return(None))
        fake_pm.project.pop("default_duration", None)

        await generation_tasks.execute_video_task(
            "demo",
            "E1S01",
            {"script_file": "episode_1.json", "prompt": {"action": "跑", "camera_motion": "Static", "dialogue": []}},
        )

        assert fake_generator.video_calls[0]["duration_seconds"] == DEFAULT_PLANNED_DURATION_SECONDS

    async def test_execute_video_task_default_duration_respects_resolution_constraint(self, monkeypatch, tmp_path):
        """Auto (no explicit duration) at a constrained resolution takes a duration within the constraint, not the first
        entry of supported_durations.

        Veo + 4k only accepts 8 s; taking the first entry 4 s would make the default setting always hit the backend's
        execution-time rejection.
        """
        project_path = prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        seed_current_storyboard(fake_pm)
        fake_generator = FakeGenerator()

        use_project_manager(monkeypatch, fake_pm)
        use_generation_context(
            monkeypatch,
            fake_resolve_ctx(
                fake_generator,
                video_provider=("gemini-aistudio", "veo-3.1-generate-preview"),
                video_resolution="4k",
                supported_durations=(4, 6, 8),
                video_request_facts=make_video_request_facts(
                    provider_id="gemini-aistudio",
                    model_id="veo-3.1-generate-preview",
                    resolution="4k",
                    allowed_durations=(8,),
                ),
            ),
        )
        use_video_thumbnail_extractor(monkeypatch, async_return(None))
        fake_pm.project.pop("default_duration", None)

        await generation_tasks.execute_video_task(
            "demo",
            "E1S01",
            {"script_file": "episode_1.json", "prompt": {"action": "跑", "camera_motion": "Static", "dialogue": []}},
        )
        assert fake_generator.video_calls[0]["duration_seconds"] == 8

    async def test_video_resolve_failure_fails_task_without_fallback(self, monkeypatch, tmp_path):
        """A video resolve failure fails the task: the exception propagates unchanged for the record, there is no
        hard-coded provider/model fallback, and the backend is not called.
        """
        project_path = prepare_files(tmp_path)
        fake_pm = _FakePM(project_path)
        fake_generator = FakeGenerator()

        async def _boom(*args, **kwargs):
            raise RuntimeError("video provider unconfigured")

        use_project_manager(monkeypatch, fake_pm)
        use_generation_context(monkeypatch, _boom)

        with pytest.raises(RuntimeError, match="video provider unconfigured"):
            await generation_tasks.execute_video_task(
                "demo",
                "E1S01",
                {
                    "script_file": "episode_1.json",
                    "prompt": {"action": "跑", "camera_motion": "Static", "dialogue": []},
                },
            )
        assert fake_generator.video_calls == []
