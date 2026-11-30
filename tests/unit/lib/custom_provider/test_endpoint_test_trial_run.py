"""Test connection: really send one generation, bill it, write to disk, TTL and cancellation.

All outbound traffic goes through respx, and billing uses the real ``Ledger`` + an in-memory database;
the criterion of this ticket is "it runs the production path", and substituting the backend or ledger
with stand-ins would change that criterion to "the stand-in was called".
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import ClassVar

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from arcreel_market_core.video_backend_contract import VideoCapabilities, VideoGenerationRequest
from lib.billing.ledger import Ledger
from lib.custom_provider.declarative_backend import DeclarativeVideoBackend
from lib.custom_provider.endpoint_test import (
    TRIAL_RUN_TTL_SECONDS,
    EndpointTestCredentials,
    EndpointTestParameters,
    TrialRunBusyError,
    TrialRunManager,
    TrialRunStatus,
    TrialRunTarget,
    declarative_target,
    provider_from_base_url,
)
from lib.db.models.api_call import ApiCall
from tests.factories import custom_endpoint_definition, image_bytes, image_endpoint_definition
from tests.fakes import PNG_BYTES, bounded_poll_clock
from tests.http_capture import capture_http

PARAMETERS = EndpointTestParameters(model="video-x", prompt="纸船顺流而下", duration_seconds=5)
CREDENTIALS = EndpointTestCredentials(base_url="https://relay.test", api_key="sk-secret-key-1234")


@pytest.fixture
def trial_runs(tmp_path: Path, db_factory: async_sessionmaker) -> TrialRunManager:
    return TrialRunManager(
        root=tmp_path / "trial_runs",
        ledger=Ledger(session_factory=db_factory),
        read_poll_timeout=_fixed_timeout,
    )


async def _fixed_timeout() -> int:
    return 600


def _target():
    return declarative_target(custom_endpoint_definition(), CREDENTIALS, PARAMETERS)


def _mock_successful_run(router) -> None:
    router.post("https://relay.test/v1/video/create").mock(return_value=httpx.Response(200, json={"task_id": "job-42"}))
    router.get("https://relay.test/v1/video/fetch/job-42").mock(
        side_effect=[
            httpx.Response(200, json={"status": "processing"}),
            httpx.Response(200, json={"status": "completed", "video_url": "https://relay.test/files/job-42.mp4"}),
        ]
    )
    router.get("https://relay.test/files/job-42.mp4").mock(return_value=httpx.Response(200, content=b"video"))


async def _await_terminal(trial_runs: TrialRunManager, run_id: str):
    """Wait for the background run to stop and fetch its terminal state."""
    run = await trial_runs.wait(run_id)
    assert run is not None
    assert run.status in (TrialRunStatus.SUCCEEDED, TrialRunStatus.FAILED)
    return run


def _mock_pending_run(router) -> asyncio.Event:
    """A run that stays in processing; the returned event is set when the submit request is sent.

    The pending billing row is stored before this shot is fired (``run.api_call_id`` is assigned at the
    same point), so waiting on this handshake means waiting for "the row the cancellation has to flip
    already exists", with no guessing how many times the event loop needs to yield.

    The first poll returns processing, and later polls hang on the request until the run is cancelled.
    ``bounded_poll_clock`` replaces the poll interval with a non-yielding wait and replaces the global
    ``time.monotonic``: if it kept returning processing, this run would poll repeatedly at the test's
    other yield points, burning the timeout budget along with the event loop's clock reads, and fail
    early with a timeout.
    """
    submitted = asyncio.Event()
    parked = asyncio.Event()
    fetches: list[httpx.Request] = []

    def _create(_request: httpx.Request) -> httpx.Response:
        submitted.set()
        return httpx.Response(200, json={"task_id": "job-42"})

    async def _fetch(request: httpx.Request) -> httpx.Response:
        if fetches:
            await parked.wait()
        fetches.append(request)
        return httpx.Response(200, json={"status": "processing"})

    router.post("https://relay.test/v1/video/create").mock(side_effect=_create)
    router.get("https://relay.test/v1/video/fetch/job-42").mock(side_effect=_fetch)
    return submitted


def _hold_result_write(monkeypatch) -> tuple[asyncio.Event, threading.Event]:
    """Hold the terminal-state disk write in its thread: returns two signals, "write started" and "release
    the write".

    In a real run the write window is only milliseconds; holding it is the only way to land the
    cancellation in that window deterministically.
    """
    loop = asyncio.get_running_loop()
    writing = asyncio.Event()
    release = threading.Event()
    write_text = Path.write_text

    def _held(path: Path, *args, **kwargs) -> int:
        if path.name == "result.json":
            loop.call_soon_threadsafe(writing.set)
            if not release.wait(timeout=10):
                raise TimeoutError("result write was not released")
        return write_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", _held)
    return writing, release


class _TierAwareBackend(DeclarativeVideoBackend):
    """A declarative endpoint that narrows capabilities at the 1080p tier: last frame unavailable, first
    frame only accepts adaptive, other tiers as the definition declares.

    Outbound traffic still uses the declarative endpoint's real path, with only an extra
    ``video_capabilities_for_tier``; this is exactly the optional member that production's
    ``resolve_video_capabilities`` probes for.
    """

    def video_capabilities_for_tier(self, service_tier: str, resolution: str | None = None) -> VideoCapabilities:
        caps = self.video_capabilities
        if resolution == "1080p":
            return replace(caps, last_frame=False, first_frame_ratio_adaptive_only=True)
        return caps


def _tier_aware_target(parameters: EndpointTestParameters) -> TrialRunTarget:
    definition = custom_endpoint_definition(
        inputs={
            "first_frame": {"source": "start_image", "encoding": "data_uri"},
            "last_frame": {"source": "end_image", "encoding": "data_uri"},
        },
        capabilities={"first_frame": True, "last_frame": True},
    )
    definition["submit"]["body"]["last_image"] = "{{ inputs.last_frame }}"
    definition["submit"]["body"]["ratio"] = "{{ aspect_ratio }}"
    target = declarative_target(definition, CREDENTIALS, parameters)

    async def build() -> _TierAwareBackend:
        return _TierAwareBackend(
            api_key=CREDENTIALS.api_key,
            base_url=CREDENTIALS.base_url,
            model=parameters.model,
            definition=definition,
            provider=target.provider,
        )

    return replace(target, build_backend=build)


IMAGE_PARAMETERS = EndpointTestParameters(model="gpt-image-2", prompt="黄昏的灯塔")


def _image_target():
    return declarative_target(image_endpoint_definition(), CREDENTIALS, IMAGE_PARAMETERS)


def _image_task(status: str, **data: object) -> httpx.Response:
    return httpx.Response(200, json={"code": 200, "data": {"status": status, **data}})


def _mock_image_submit(router) -> None:
    router.post("https://relay.test/v1/images/generations").mock(
        return_value=httpx.Response(200, json={"code": 200, "data": [{"status": "submitted", "task_id": "task_9"}]})
    )


class TestImageDefinitionTrialRun:
    async def test_an_image_definition_runs_to_an_image_artifact(
        self, trial_runs: TrialRunManager, db_factory: async_sessionmaker
    ):
        with capture_http() as router, bounded_poll_clock():
            _mock_image_submit(router)
            router.get("https://relay.test/v1/tasks/task_9").mock(
                side_effect=[
                    _image_task("processing"),
                    _image_task("completed", result={"images": [{"url": ["https://cdn.test/img/a.png"]}]}),
                ]
            )
            router.get("https://cdn.test/img/a.png").mock(return_value=httpx.Response(200, content=PNG_BYTES))
            started = await trial_runs.start(_image_target(), IMAGE_PARAMETERS)
            run = await _await_terminal(trial_runs, started.id)

        assert run.status is TrialRunStatus.SUCCEEDED
        assert run.media_type == "image"
        assert run.has_artifact
        assert trial_runs.artifact_path(run.id).read_bytes() == PNG_BYTES
        assert run.extractions["poll"]["image_url"] == "https://cdn.test/img/a.png"
        async with db_factory() as session:
            rows = (await session.execute(select(ApiCall))).scalars().all()
        assert [row.call_type for row in rows] == ["image"]

    async def test_a_base64_image_lands_as_the_artifact_and_is_reported_by_size(self, trial_runs: TrialRunManager):
        definition = image_endpoint_definition()
        definition["poll"]["extract"]["image_b64"] = ["$.data.result.images[0].b64_json"]
        encoded = base64.b64encode(PNG_BYTES * 64).decode("ascii")
        with capture_http() as router, bounded_poll_clock():
            _mock_image_submit(router)
            router.get("https://relay.test/v1/tasks/task_9").mock(
                return_value=_image_task("completed", result={"images": [{"b64_json": encoded}]})
            )
            started = await trial_runs.start(
                declarative_target(definition, CREDENTIALS, IMAGE_PARAMETERS), IMAGE_PARAMETERS
            )
            run = await _await_terminal(trial_runs, started.id)

        assert run.status is TrialRunStatus.SUCCEEDED
        assert trial_runs.artifact_path(run.id).read_bytes() == PNG_BYTES * 64
        assert run.extractions["poll"]["image_bytes"] == len(PNG_BYTES * 64)
        assert run.video_url is None
        assert encoded not in json.dumps(run.extractions)

    @pytest.mark.parametrize(
        ("poll_body", "reason"),
        [
            (_image_task("failed", error={"message": "content policy violation"}), "content policy violation"),
            (_image_task("cancelled"), "cancelled"),
        ],
    )
    async def test_a_provider_side_failure_lands_as_a_failed_image_run(
        self, trial_runs: TrialRunManager, poll_body: httpx.Response, reason: str
    ):
        with capture_http() as router, bounded_poll_clock():
            _mock_image_submit(router)
            router.get("https://relay.test/v1/tasks/task_9").mock(return_value=poll_body)
            started = await trial_runs.start(_image_target(), IMAGE_PARAMETERS)
            run = await _await_terminal(trial_runs, started.id)

        assert run.status is TrialRunStatus.FAILED
        assert run.media_type == "image"
        assert not run.has_artifact
        assert reason in (run.error or "")

    async def test_reference_images_beyond_the_effective_limit_are_rejected_before_billing(
        self, trial_runs: TrialRunManager, db_factory: async_sessionmaker, tmp_path: Path
    ):
        """测试连接与生产出图读同一个参考图上限：qwen-image-2.0 的条目记 3 张，带 4 张在提交前拒绝、不记账。"""
        from lib.backends.image_backends.dashscope import DashScopeImageBackend

        parameters = EndpointTestParameters(model="qwen-image-2.0", prompt="黄昏的灯塔")

        async def build() -> DashScopeImageBackend:
            return DashScopeImageBackend(api_key="sk-test", model=parameters.model)

        refs = []
        for index in range(4):
            ref = tmp_path / f"ref{index}.png"
            ref.write_bytes(image_bytes())
            refs.append(ref)
        target = TrialRunTarget(provider="dashscope", model=parameters.model, build_backend=build, media_type="image")
        with capture_http() as router, bounded_poll_clock():
            started = await trial_runs.start(target, parameters, assets={"reference_images": refs})
            run = await _await_terminal(trial_runs, started.id)

        assert run.status is TrialRunStatus.FAILED
        assert "image_reference_images_exceeded" in (run.error or "")
        assert router.calls.call_count == 0
        async with db_factory() as session:
            rows = (await session.execute(select(ApiCall))).scalars().all()
        assert rows == []


class TestTrialRun:
    async def test_runs_the_production_path_to_a_terminal_state(self, trial_runs: TrialRunManager):
        with capture_http() as router, bounded_poll_clock():
            _mock_successful_run(router)
            started = await trial_runs.start(_target(), PARAMETERS)
            run = await _await_terminal(trial_runs, started.id)

        assert run.status is TrialRunStatus.SUCCEEDED
        assert run.video_url == "https://relay.test/files/job-42.mp4"
        assert trial_runs.artifact_path(run.id) is not None
        assert trial_runs.artifact_path(run.id).read_bytes() == b"video"

    async def test_records_the_call_in_the_ledger(self, trial_runs: TrialRunManager, db_factory: async_sessionmaker):
        with capture_http() as router, bounded_poll_clock():
            _mock_successful_run(router)
            started = await trial_runs.start(_target(), PARAMETERS)
            run = await _await_terminal(trial_runs, started.id)

        async with db_factory() as session:
            rows = (await session.execute(select(ApiCall))).scalars().all()
        assert len(rows) == 1
        assert rows[0].id == run.api_call_id
        assert rows[0].status == "success"
        assert rows[0].call_type == "video"
        assert rows[0].task_id is None
        assert rows[0].purpose == "endpoint_trial"
        # Inline credentials have no provider identity, so billing uses the host of base_url; only then can
        # the bill show where the money went.
        assert rows[0].provider == "relay.test"

    async def test_result_carries_the_rendered_request_responses_and_extractions(self, trial_runs: TrialRunManager):
        with capture_http() as router, bounded_poll_clock():
            _mock_successful_run(router)
            started = await trial_runs.start(
                _target(), PARAMETERS, request_preview={"method": "POST", "url": "https://relay.test/v1/video/create"}
            )
            run = await _await_terminal(trial_runs, started.id)

        assert run.request == {"method": "POST", "url": "https://relay.test/v1/video/create"}
        assert run.submit_response == {"task_id": "job-42"}
        assert len(run.poll_responses) == 2
        assert run.extractions["submit"]["task_id"] == "job-42"
        assert run.extractions["poll"]["status"] == "succeeded"

    async def test_submit_retry_keeps_the_successful_submit_response(self, trial_runs: TrialRunManager):
        with capture_http() as router, bounded_poll_clock():
            router.post("https://relay.test/v1/video/create").mock(
                side_effect=[
                    httpx.Response(429, json={"error": "busy"}),
                    httpx.Response(200, json={"task_id": "job-42"}),
                ]
            )
            router.get("https://relay.test/v1/video/fetch/job-42").mock(
                side_effect=[
                    httpx.Response(200, json={"status": "processing"}),
                    httpx.Response(
                        200,
                        json={"status": "completed", "video_url": "https://relay.test/files/job-42.mp4"},
                    ),
                ]
            )
            router.get("https://relay.test/files/job-42.mp4").mock(return_value=httpx.Response(200, content=b"video"))

            started = await trial_runs.start(_target(), PARAMETERS)
            run = await _await_terminal(trial_runs, started.id)

        assert run.status is TrialRunStatus.SUCCEEDED, run.error
        assert run.submit_response == {"task_id": "job-42"}
        assert run.poll_responses == [
            {"status": "processing"},
            {"status": "completed", "video_url": "https://relay.test/files/job-42.mp4"},
        ]

    async def test_result_response_is_not_counted_as_polling(self, trial_runs: TrialRunManager):
        definition = custom_endpoint_definition()
        definition["poll"]["extract"] = {"status": ["$.status"], "result_id": ["$.result_id"]}
        definition["result"] = {
            "method": "GET",
            "url": "{{ base_url }}/v1/video/result/{{ result_id }}",
            "extract": {"video_url": ["$.video_url"]},
        }
        poll_body = {"status": "completed", "result_id": "result-9"}
        result_body = {"video_url": "https://relay.test/files/job-42.mp4"}

        with capture_http() as router, bounded_poll_clock(step=1.0):
            router.post("https://relay.test/v1/video/create").mock(
                return_value=httpx.Response(200, json={"task_id": "job-42"})
            )
            router.get("https://relay.test/v1/video/fetch/job-42").mock(
                return_value=httpx.Response(200, json=poll_body)
            )
            router.get("https://relay.test/v1/video/result/result-9").mock(
                return_value=httpx.Response(200, json=result_body)
            )
            router.get("https://relay.test/files/job-42.mp4").mock(return_value=httpx.Response(200, content=b"video"))

            target = declarative_target(definition, CREDENTIALS, PARAMETERS)
            started = await trial_runs.start(target, PARAMETERS)
            run = await _await_terminal(trial_runs, started.id)

        assert run.status is TrialRunStatus.SUCCEEDED, run.error
        assert run.poll_responses == [poll_body]
        assert run.result_response == result_body
        assert run.extractions["poll"]["status"] == "succeeded"
        assert run.extractions["result"]["video_url"] == result_body["video_url"]

    async def test_terminal_result_is_read_from_disk(self, trial_runs: TrialRunManager):
        with capture_http() as router, bounded_poll_clock():
            _mock_successful_run(router)
            started = await trial_runs.start(_target(), PARAMETERS)
            await _await_terminal(trial_runs, started.id)

        stored = json.loads((trial_runs.root / started.id / "result.json").read_text(encoding="utf-8"))
        assert stored["status"] == "succeeded"
        assert trial_runs.get(started.id).video_url == stored["video_url"]

    async def test_a_declared_capability_violation_is_rejected_before_billing(
        self, trial_runs: TrialRunManager, db_factory: async_sessionmaker, tmp_path: Path
    ):
        """The production path runs the capability gate before billing; test connection uses the same gate:
        a violating request sends not a byte and bills not a cent.
        """
        face = tmp_path / "face.png"
        face.write_bytes(image_bytes())
        with capture_http() as router, bounded_poll_clock():
            # The fixture definition only declares first_frame, so the reference image path is unavailable
            # (max_reference_images=0).
            started = await trial_runs.start(_target(), PARAMETERS, assets={"reference_images": [face]})
            run = await _await_terminal(trial_runs, started.id)

        assert run.status is TrialRunStatus.FAILED
        assert router.calls.call_count == 0
        async with db_factory() as session:
            rows = (await session.execute(select(ApiCall))).scalars().all()
        assert rows == []

    async def test_a_reference_driven_endpoint_passes_the_gate_without_a_first_frame(
        self, tmp_path: Path, trial_runs: TrialRunManager
    ):
        """A reference-driven endpoint (such as S2V) has no first frame but carries reference images: the
        gate looks at the whole slot plan and must not treat it as pure text-to-video.
        """
        definition = custom_endpoint_definition(
            inputs={"refs": {"source": "reference_images", "encoding": "data_uri"}},
            capabilities={"text_to_video": False, "max_reference_images": 3},
        )
        definition["submit"]["body"] = {
            "model": "{{ model }}",
            "prompt": "{{ prompt }}",
            "subject_reference": "{{ inputs.refs }}",
        }
        face = tmp_path / "face.png"
        face.write_bytes(image_bytes())

        with capture_http() as router, bounded_poll_clock():
            _mock_successful_run(router)
            started = await trial_runs.start(
                declarative_target(definition, CREDENTIALS, PARAMETERS),
                PARAMETERS,
                assets={"reference_images": [face]},
            )
            run = await _await_terminal(trial_runs, started.id)

        assert run.status is TrialRunStatus.SUCCEEDED, run.error

    async def test_a_first_frame_request_sends_the_adaptive_ratio_when_the_endpoint_requires_it(
        self, tmp_path: Path, trial_runs: TrialRunManager, db_factory: async_sessionmaker
    ):
        """An endpoint declaring first_frame_ratio_adaptive_only only accepts adaptive; the ledger still
        records the ratio the user intended.
        """
        definition = custom_endpoint_definition(
            capabilities={"first_frame": True, "first_frame_ratio_adaptive_only": True}
        )
        definition["submit"]["body"]["ratio"] = "{{ aspect_ratio }}"
        frame = tmp_path / "frame.png"
        frame.write_bytes(image_bytes())

        with capture_http() as router, bounded_poll_clock():
            _mock_successful_run(router)
            submit = router.post("https://relay.test/v1/video/create").mock(
                return_value=httpx.Response(200, json={"task_id": "job-42"})
            )
            started = await trial_runs.start(
                declarative_target(definition, CREDENTIALS, PARAMETERS),
                PARAMETERS,
                assets={"start_image": frame},
            )
            run = await _await_terminal(trial_runs, started.id)

        assert run.status is TrialRunStatus.SUCCEEDED, run.error
        assert json.loads(submit.calls.last.request.content)["ratio"] == "adaptive"
        async with db_factory() as session:
            rows = (await session.execute(select(ApiCall))).scalars().all()
        assert rows[0].aspect_ratio == PARAMETERS.aspect_ratio

    @pytest.mark.parametrize(
        ("resolution", "expected", "error_code"),
        [("1080p", "failed", "video_last_frame_unsupported"), ("720p", "succeeded", None)],
    )
    async def test_the_gate_reads_the_capabilities_narrowed_to_the_requested_resolution(
        self,
        tmp_path: Path,
        trial_runs: TrialRunManager,
        db_factory: async_sessionmaker,
        resolution: str,
        expected: str,
        error_code: str | None,
    ):
        """A tier-aware endpoint narrows capabilities by the requested resolution: requests production
        refuses on the narrowed capabilities are refused by test connection too.
        """
        parameters = replace(PARAMETERS, resolution=resolution)
        frame = tmp_path / "frame.png"
        frame.write_bytes(image_bytes())
        last = tmp_path / "last.png"
        last.write_bytes(image_bytes())

        with capture_http() as router, bounded_poll_clock():
            _mock_successful_run(router)
            started = await trial_runs.start(
                _tier_aware_target(parameters), parameters, assets={"start_image": frame, "end_image": last}
            )
            run = await _await_terminal(trial_runs, started.id)

        assert run.status is TrialRunStatus(expected), run.error
        if error_code is not None:
            assert (run.error or "").startswith(f"[{error_code}]")
        async with db_factory() as session:
            rows = (await session.execute(select(ApiCall))).scalars().all()
        assert len(rows) == (1 if expected == "succeeded" else 0)

    async def test_the_adaptive_ratio_follows_the_capabilities_narrowed_to_the_requested_resolution(
        self, tmp_path: Path, trial_runs: TrialRunManager
    ):
        """The ratio override and the capability gate read the same narrowed result: an endpoint that
        declares adaptive only at that resolution must also be sent adaptive.
        """
        parameters = replace(PARAMETERS, resolution="1080p")
        frame = tmp_path / "frame.png"
        frame.write_bytes(image_bytes())

        with capture_http() as router, bounded_poll_clock():
            _mock_successful_run(router)
            submit = router.post("https://relay.test/v1/video/create").mock(
                return_value=httpx.Response(200, json={"task_id": "job-42"})
            )
            started = await trial_runs.start(_tier_aware_target(parameters), parameters, assets={"start_image": frame})
            run = await _await_terminal(trial_runs, started.id)

        assert run.status is TrialRunStatus.SUCCEEDED, run.error
        assert json.loads(submit.calls.last.request.content)["ratio"] == "adaptive"

    async def test_a_provider_failure_lands_as_a_failed_run(self, trial_runs: TrialRunManager):
        with capture_http() as router, bounded_poll_clock():
            router.post("https://relay.test/v1/video/create").mock(
                return_value=httpx.Response(200, json={"error": {"message": "quota exceeded"}})
            )
            started = await trial_runs.start(_target(), PARAMETERS)
            run = await _await_terminal(trial_runs, started.id)

        assert run.status is TrialRunStatus.FAILED
        assert "quota exceeded" in (run.error or "")

    async def test_a_backend_that_cannot_be_built_is_not_billed(
        self, trial_runs: TrialRunManager, db_factory: async_sessionmaker
    ):
        """When assembly fails not a single byte has gone out, so the ledger should not gain a call."""

        async def _explode():
            raise ValueError("自定义供应商 custom-9 不存在")

        target = TrialRunTarget(provider="custom-9", model="video-x", build_backend=_explode)
        started = await trial_runs.start(target, PARAMETERS)
        run = await _await_terminal(trial_runs, started.id)

        assert run.status is TrialRunStatus.FAILED
        assert run.api_call_id is None
        async with db_factory() as session:
            assert (await session.execute(select(ApiCall))).scalars().all() == []


class _RecordingBackend(DeclarativeVideoBackend):
    """Record the request the backend actually receives; outbound traffic still uses the declarative
    endpoint's real path.
    """

    requests: ClassVar[list[VideoGenerationRequest]] = []

    async def generate(self, request: VideoGenerationRequest):
        type(self).requests.append(request)
        return await super().generate(request)


class TestBuiltinUserAddedOverrides:
    """User-added models under a built-in provider: test connection layers the user's capability overrides
    on the gate just like production execution (docs/adr/0104).
    """

    @pytest.fixture
    def builtin_target(self):
        from lib.catalog import query as catalog

        def install(overrides: dict[str, object], *, declared_last_frame: bool) -> TrialRunTarget:
            catalog.install_user_added_models(
                [catalog.UserAddedModel("ark", PARAMETERS.model, "video", capability_overrides=overrides)]
            )
            definition = custom_endpoint_definition(
                inputs={
                    "first_frame": {"source": "start_image", "encoding": "data_uri"},
                    "last_frame": {"source": "end_image", "encoding": "data_uri"},
                },
                capabilities={"first_frame": True, "last_frame": declared_last_frame, "max_prompt_chars": 100},
            )
            definition["submit"]["body"]["last_image"] = "{{ inputs.last_frame }}"
            _RecordingBackend.requests = []

            async def build() -> _RecordingBackend:
                return _RecordingBackend(
                    api_key=CREDENTIALS.api_key,
                    base_url=CREDENTIALS.base_url,
                    model=PARAMETERS.model,
                    definition=definition,
                    provider="ark",
                )

            from lib.backends.backend_assembly.specs import builtin_video_snapshot

            return TrialRunTarget(
                "ark",
                PARAMETERS.model,
                build_backend=build,
                snapshot=builtin_video_snapshot("ark", PARAMETERS.model, endpoint="ark-seedance-2"),
            )

        yield install
        catalog.install_user_added_models(())

    def _frames(self, tmp_path: Path) -> dict[str, Path]:
        frame = tmp_path / "frame.png"
        frame.write_bytes(image_bytes())
        last = tmp_path / "last.png"
        last.write_bytes(image_bytes())
        return {"start_image": frame, "end_image": last}

    async def test_relaxed_override_passes_and_rides_the_request(
        self, tmp_path: Path, trial_runs: TrialRunManager, builtin_target
    ):
        target = builtin_target({"last_frame": True, "max_prompt_chars": 200}, declared_last_frame=True)

        with capture_http() as router, bounded_poll_clock():
            _mock_successful_run(router)
            started = await trial_runs.start(target, PARAMETERS, assets=self._frames(tmp_path))
            run = await _await_terminal(trial_runs, started.id)

        assert run.status is TrialRunStatus.SUCCEEDED, run.error
        caps = _RecordingBackend.requests[0].video_capabilities
        assert caps.last_frame is True
        assert caps.max_prompt_chars == 200

    async def test_narrowed_override_is_rejected_before_billing(
        self, tmp_path: Path, trial_runs: TrialRunManager, db_factory: async_sessionmaker, builtin_target
    ):
        target = builtin_target({"last_frame": False}, declared_last_frame=True)

        with capture_http() as router, bounded_poll_clock():
            started = await trial_runs.start(target, PARAMETERS, assets=self._frames(tmp_path))
            run = await _await_terminal(trial_runs, started.id)

        assert run.status is TrialRunStatus.FAILED
        assert (run.error or "").startswith("[video_last_frame_unsupported]")
        assert router.calls.call_count == 0
        async with db_factory() as session:
            assert (await session.execute(select(ApiCall))).scalars().all() == []


class TestConcurrencyAndCancel:
    async def test_a_second_run_for_the_same_user_is_refused(self, trial_runs: TrialRunManager):
        with capture_http() as router, bounded_poll_clock():
            _mock_successful_run(router)
            first = await trial_runs.start(_target(), PARAMETERS)
            with pytest.raises(TrialRunBusyError):
                await trial_runs.start(_target(), PARAMETERS)
            await _await_terminal(trial_runs, first.id)

    async def test_a_new_run_is_allowed_after_the_previous_one_finishes(self, trial_runs: TrialRunManager):
        with capture_http() as router, bounded_poll_clock():
            _mock_successful_run(router)
            first = await trial_runs.start(_target(), PARAMETERS)
            await _await_terminal(trial_runs, first.id)
            _mock_successful_run(router)
            second = await trial_runs.start(_target(), PARAMETERS)
            await _await_terminal(trial_runs, second.id)

        assert second.id != first.id

    async def test_cancel_settles_the_call_as_cancelled_and_frees_the_slot(
        self, trial_runs: TrialRunManager, db_factory: async_sessionmaker
    ):
        with capture_http() as router, bounded_poll_clock():
            submitted = _mock_pending_run(router)
            started = await trial_runs.start(_target(), PARAMETERS)
            await submitted.wait()

            assert await trial_runs.cancel(started.id) is True
            # After cancellation the slot is freed at once: the user can send again right after changing
            # parameters.
            _mock_successful_run(router)
            retried = await trial_runs.start(_target(), PARAMETERS)
            await _await_terminal(trial_runs, retried.id)

        async with db_factory() as session:
            rows = (await session.execute(select(ApiCall).order_by(ApiCall.id))).scalars().all()
        assert [row.status for row in rows] == ["cancelled", "success"]
        assert trial_runs.get(started.id) is None

    async def test_cancelling_an_unknown_run_reports_nothing_to_cancel(self, trial_runs: TrialRunManager):
        assert await trial_runs.cancel("no-such-run") is False

    async def test_a_failed_settlement_still_frees_the_slot(self, trial_runs: TrialRunManager, monkeypatch):
        """When settlement raises, the task has already stopped and been removed: if the slot is not
        returned it stays busy forever, and retrying the cancel only gives 404.
        """

        async def _boom(*, call_id: int) -> None:
            raise RuntimeError("db down")

        with capture_http() as router, bounded_poll_clock():
            submitted = _mock_pending_run(router)
            started = await trial_runs.start(_target(), PARAMETERS)
            await submitted.wait()

            monkeypatch.setattr(trial_runs._ledger, "resume_cancelled", _boom)
            with pytest.raises(RuntimeError):
                await trial_runs.cancel(started.id)

            monkeypatch.undo()
            _mock_successful_run(router)
            retried = await trial_runs.start(_target(), PARAMETERS)
            await _await_terminal(trial_runs, retried.id)

    async def test_a_failed_directory_frees_the_slot(self, trial_runs: TrialRunManager, monkeypatch):
        """When creating the result directory fails, the slot has not been given up, so later tests would be
        refused as busy forever, and there is no task yet for a cancel to stop.
        """

        def _boom(*_args, **_kwargs) -> None:
            raise OSError("disk full")

        monkeypatch.setattr(Path, "mkdir", _boom)
        with pytest.raises(OSError, match="disk full"):
            await trial_runs.start(_target(), PARAMETERS)

        monkeypatch.undo()
        with capture_http() as router, bounded_poll_clock():
            _mock_successful_run(router)
            retried = await trial_runs.start(_target(), PARAMETERS)
            await _await_terminal(trial_runs, retried.id)

    async def test_shutdown_keeps_draining_after_a_failed_settlement(
        self, tmp_path: Path, file_db_factory: async_sessionmaker, monkeypatch
    ):
        """A run whose settlement fails must not interrupt shutdown: otherwise none of the later runs would
        stop, and later steps such as closing the database would be skipped too.
        """
        # Two runs bill concurrently: the in-memory database has only one shared connection, and one side's
        # commit or rollback would take the other side's uncommitted writes with it, so this uses a file
        # database with separate connections.
        trial_runs = TrialRunManager(
            root=tmp_path / "trial_runs",
            ledger=Ledger(session_factory=file_db_factory),
            read_poll_timeout=_fixed_timeout,
        )
        settled: list[int] = []
        original = trial_runs._ledger.resume_cancelled

        async def _boom_once(*, call_id: int) -> None:
            if not settled:
                settled.append(call_id)
                raise RuntimeError("db down")
            settled.append(call_id)
            await original(call_id=call_id)

        with capture_http() as router, bounded_poll_clock():
            submitted = _mock_pending_run(router)
            first = await trial_runs.start(_target(), PARAMETERS, user_id="user-a")
            await submitted.wait()
            submitted.clear()
            second = await trial_runs.start(_target(), PARAMETERS, user_id="user-b")
            await submitted.wait()

            monkeypatch.setattr(trial_runs._ledger, "resume_cancelled", _boom_once)
            await trial_runs.shutdown()

        assert len(settled) == 2
        assert trial_runs.get(first.id) is None
        assert trial_runs.get(second.id) is None

    async def test_shutdown_settles_every_active_run_as_cancelled(
        self, trial_runs: TrialRunManager, db_factory: async_sessionmaker
    ):
        """Process shutdown must not leave pending billing rows to a process that will not come back."""
        with capture_http() as router, bounded_poll_clock():
            submitted = _mock_pending_run(router)
            started = await trial_runs.start(_target(), PARAMETERS)
            await submitted.wait()

            await trial_runs.shutdown()

        async with db_factory() as session:
            rows = (await session.execute(select(ApiCall))).scalars().all()
        assert [row.status for row in rows] == ["cancelled"]
        assert trial_runs.get(started.id) is None

    async def test_a_cancel_after_the_provider_succeeded_keeps_the_result(
        self, trial_runs: TrialRunManager, db_factory: async_sessionmaker, monkeypatch
    ):
        """A cancellation that arrives after the provider already returned successfully, while the result is
        being written: the money is spent and billed as success, so the result must not be deleted.
        """
        with capture_http() as router, bounded_poll_clock():
            _mock_successful_run(router)
            writing, release = _hold_result_write(monkeypatch)
            started = await trial_runs.start(_target(), PARAMETERS)
            await writing.wait()

            assert await trial_runs.cancel(started.id) is False
            release.set()
            run = await _await_terminal(trial_runs, started.id)

        assert run.status is TrialRunStatus.SUCCEEDED
        assert trial_runs.artifact_path(started.id) is not None
        async with db_factory() as session:
            rows = (await session.execute(select(ApiCall))).scalars().all()
        assert [row.status for row in rows] == ["success"]

    async def test_shutdown_keeps_a_run_that_is_already_settling(
        self, trial_runs: TrialRunManager, db_factory: async_sessionmaker, monkeypatch
    ):
        """Shutdown draining hits a run that is writing to disk: wait for it to finish and do not delete the
        directory as a cancellation.
        """
        with capture_http() as router, bounded_poll_clock():
            _mock_successful_run(router)
            writing, release = _hold_result_write(monkeypatch)
            started = await trial_runs.start(_target(), PARAMETERS)
            await writing.wait()

            shutdown = asyncio.create_task(trial_runs.shutdown())
            await asyncio.sleep(0)
            release.set()
            await shutdown

        run = trial_runs.get(started.id)
        assert run is not None
        assert run.status is TrialRunStatus.SUCCEEDED
        async with db_factory() as session:
            rows = (await session.execute(select(ApiCall))).scalars().all()
        assert [row.status for row in rows] == ["success"]

    @pytest.mark.parametrize("stop", ["cancel", "shutdown"])
    async def test_cancellation_during_backend_artifact_write_keeps_the_success(
        self, trial_runs: TrialRunManager, db_factory: async_sessionmaker, monkeypatch, stop: str
    ):
        loop = asyncio.get_running_loop()
        writing = asyncio.Event()
        release = threading.Event()
        write_bytes = Path.write_bytes

        def held_write(path: Path, data: bytes) -> int:
            loop.call_soon_threadsafe(writing.set)
            if not release.wait(timeout=10):
                raise TimeoutError("artifact write was not released")
            return write_bytes(path, data)

        monkeypatch.setattr(Path, "write_bytes", held_write)
        definition = image_endpoint_definition()
        definition["poll"]["extract"]["image_b64"] = ["$.data.result.images[0].b64_json"]
        with capture_http() as router, bounded_poll_clock():
            _mock_image_submit(router)
            router.get("https://relay.test/v1/tasks/task_9").mock(
                return_value=_image_task(
                    "completed", result={"images": [{"b64_json": base64.b64encode(PNG_BYTES).decode("ascii")}]}
                )
            )
            started = await trial_runs.start(
                declarative_target(definition, CREDENTIALS, IMAGE_PARAMETERS), IMAGE_PARAMETERS
            )
            try:
                await writing.wait()
                stopping = asyncio.create_task(
                    trial_runs.cancel(started.id) if stop == "cancel" else trial_runs.shutdown()
                )
                await asyncio.sleep(0)
            finally:
                release.set()
            stopped = await stopping

        if stop == "cancel":
            assert stopped is False
        run = trial_runs.get(started.id)
        assert run is not None
        assert run.status is TrialRunStatus.SUCCEEDED
        assert trial_runs.artifact_path(started.id).read_bytes() == PNG_BYTES
        async with db_factory() as session:
            rows = (await session.execute(select(ApiCall))).scalars().all()
        assert [row.status for row in rows] == ["success"]


class TestRunIdShape:
    """run_id is a path segment passed by the caller: values not in the generated format must not reach
    paths on disk.
    """

    def test_a_traversal_shaped_run_id_reads_nothing(self, trial_runs: TrialRunManager):
        # Put a result.json one level above root: ``root/../result.json`` points exactly at it, so an
        # out-of-bounds read would hit it.
        (trial_runs.root.parent / "result.json").write_text("{}", encoding="utf-8")

        assert trial_runs.get("..") is None
        assert trial_runs.artifact_path("..") is None

    async def test_a_generated_run_id_still_round_trips(self, trial_runs: TrialRunManager):
        with capture_http() as router, bounded_poll_clock():
            _mock_successful_run(router)
            started = await trial_runs.start(_target(), PARAMETERS)
            await _await_terminal(trial_runs, started.id)

        assert trial_runs.get(started.id) is not None


class TestRetention:
    def test_results_older_than_the_ttl_are_purged(self, trial_runs: TrialRunManager):
        stale = trial_runs.root / "stale"
        stale.mkdir(parents=True)
        (stale / "result.json").write_text("{}", encoding="utf-8")
        fresh = trial_runs.root / "fresh"
        fresh.mkdir(parents=True)

        removed = trial_runs.purge_expired(now=time.time() + TRIAL_RUN_TTL_SECONDS + 1)

        assert removed == 2
        assert not stale.exists()

    def test_a_result_file_with_ill_typed_fields_reads_as_missing(self, trial_runs: TrialRunManager):
        """A broken result file takes the controlled failure path: the read endpoint returns 404, rather
        than letting response validation blow up as a 500 on the way out.
        """
        run_id = "0" * 32
        (trial_runs.root / run_id).mkdir(parents=True)
        (trial_runs.root / run_id / "result.json").write_text(
            json.dumps({"id": run_id, "status": "succeeded", "finished_at": "invalid"}), encoding="utf-8"
        )

        assert trial_runs.get(run_id) is None

    async def test_a_result_past_the_ttl_is_no_longer_readable(self, trial_runs: TrialRunManager):
        """The read endpoint checks expiry itself: on a server with no new runs for a long time, cleanup
        would never be triggered.
        """
        with capture_http() as router, bounded_poll_clock():
            _mock_successful_run(router)
            started = await trial_runs.start(_target(), PARAMETERS)
            await _await_terminal(trial_runs, started.id)

        assert trial_runs.get(started.id) is not None
        aged = time.time() - TRIAL_RUN_TTL_SECONDS - 1
        os.utime(trial_runs.root / started.id, (aged, aged))

        assert trial_runs.get(started.id) is None
        assert trial_runs.artifact_path(started.id) is None

    def test_a_result_within_the_ttl_survives(self, trial_runs: TrialRunManager):
        recent = trial_runs.root / "recent"
        recent.mkdir(parents=True)

        assert trial_runs.purge_expired() == 0
        assert recent.exists()

    def test_provider_falls_back_to_the_host_of_the_base_url(self):
        assert provider_from_base_url("https://relay.test/v1") == "relay.test"
