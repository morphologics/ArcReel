"""Unit tests for MediaGenerator.resume_video_async.

Concerns:
- the resume path writes no new pending row (opens no accounting bracket)
- the pending call row is looked up via api_calls.task_id, and ledger.resume_success / resume_failed flip pending precisely
- after a successful resume one paid version is saved; formal media decide current atomically via the staging callback,
  non-formal requests append and select the new version directly
- ResumeExpiredError propagates up the call chain and pending flips to failed
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

from arcreel_market_core.video_backend_contract import ResumeExpiredError
from lib.generation.media_generator import MediaGenerator
from tests.fakes import FakeConfigResolver, select_formal_video, write_backend_output, write_generation_targets


class _FakeVideoResult:
    def __init__(
        self,
        *,
        seed: int | None = None,
        provenance: dict[str, Any] | None = None,
        warnings: tuple[dict[str, Any], ...] = (),
    ) -> None:
        self.video_uri = "video-uri-resume"
        self.usage_tokens = 0
        self.generate_audio = True
        self.duration_seconds = 8
        self.seed = seed
        self.provenance = provenance
        self.warnings = warnings


class _FakeVideoBackend:
    name = "fake-video"
    model = "video-model"

    def __init__(self, *, raises: Exception | None = None, result: _FakeVideoResult | None = None) -> None:
        self.calls: list[Any] = []
        self.raises = raises
        self._result = result

    async def generate(self, request):
        raise AssertionError("generate 不应被 resume 路径调用")

    async def resume_video(self, job_id, request):
        self.calls.append((job_id, request))
        if self.raises is not None:
            raise self.raises
        await write_backend_output(request.output_path, b"fake-resume-video")
        return self._result if self._result is not None else _FakeVideoResult()


class _FakeVersions:
    """Simulates VersionManager's ensure_current_tracked / add_version / get_current_version."""

    def __init__(self, *, initial_version: int = 0) -> None:
        self._version = initial_version
        self.ensure_calls: list[dict[str, Any]] = []
        self.add_calls: list[dict[str, Any]] = []

    def ensure_current_tracked(self, **kwargs):
        self.ensure_calls.append(kwargs)
        if self._version <= 0:
            self._version = 1
            self.add_calls.append(kwargs)
            return self._version
        return None

    def add_version(self, **kwargs):
        self.add_calls.append(kwargs)
        self._version += 1
        return self._version

    def get_current_version(self, _resource_type, _resource_id):
        return self._version


class _ProbeVideoBackend(_FakeVideoBackend):
    """Records a snapshot of add_calls when resume_video fires, used to assert that add_version happens only after the download."""

    def __init__(self, versions: _FakeVersions) -> None:
        super().__init__()
        self._versions = versions
        self.add_calls_at_resume: int | None = None

    async def resume_video(self, job_id, request):
        self.add_calls_at_resume = len(self._versions.add_calls)
        return await super().resume_video(job_id, request)


class _FakeLedgerCall:
    def __init__(self, call_id: int) -> None:
        self.call_id = call_id
        self.declared = False
        self.result: Any = None
        self.usage: Any = None

    def success(self, result: Any, *, usage: Any = None) -> None:
        self.declared = True
        self.result = result
        self.usage = usage


class _FakeLedger:
    """Fake accounting ledger: the resume path should only go through resume_success/resume_failed and open no accounting bracket.

    ``started`` captures brackets opened by mistake (should always be empty); ``resumed`` captures the resume backfill arguments (including the
    backend result object handed over), the new main seam. ``lookups`` captures the arguments of looking up call rows by task.
    """

    def __init__(self, *, pending_call_id: int | None = 42) -> None:
        self.started: list[dict[str, Any]] = []
        self.resumed: list[dict[str, Any]] = []
        self.lookups: list[str] = []
        self._pending_call_id = pending_call_id
        self._n = 0
        self._resume_affected = 1

    async def pending_call_id_for_task(self, task_id: str) -> int | None:
        self.lookups.append(task_id)
        return self._pending_call_id

    @asynccontextmanager
    async def record(self, **kwargs):
        self._n += 1
        self.started.append(kwargs)
        call = _FakeLedgerCall(self._n)
        try:
            yield call
        except asyncio.CancelledError:
            raise
        except Exception:
            raise

    async def resume_success(
        self, *, call_id: int, result: Any, usage: Any = None, service_tier: str = "default"
    ) -> int:
        self.resumed.append(
            {"status": "success", "call_id": call_id, "result": result, "usage": usage, "service_tier": service_tier}
        )
        return self._resume_affected

    async def resume_failed(self, *, call_id: int, failure: BaseException | str | None = None) -> int:
        self.resumed.append({"status": "failed", "call_id": call_id, "failure": failure})
        return self._resume_affected


def _build_generator(tmp_path: Path, *, initial_version: int = 0) -> MediaGenerator:
    gen = object.__new__(MediaGenerator)
    gen.project_path = tmp_path / "projects" / "demo"
    gen.project_path.mkdir(parents=True, exist_ok=True)
    write_generation_targets(gen.project_path, segments=("E1S01",), video_units=("E1U1",))
    gen.project_name = "demo"
    gen._rate_limiter = None
    gen._image_backend = None
    gen._video_backend = _FakeVideoBackend()
    gen._video_provider_id = "custom-1"
    gen._user_id = "default"
    gen._config = FakeConfigResolver()
    gen.versions = _FakeVersions(initial_version=initial_version)
    gen.ledger = _FakeLedger()
    return gen


@pytest.mark.asyncio
async def test_resume_does_not_open_record_bracket(tmp_path):
    gen = _build_generator(tmp_path)

    await gen.resume_video_async(
        job_id="provider-job-1",
        resource_type="videos",
        resource_id="E1S01",
        task_id="T-1",
    )

    # Resume writes no new pending row: only resume_success/resume_failed backfill, no accounting bracket opened
    assert gen.ledger.started == [], "resume 不应开记账括号"


@pytest.mark.asyncio
async def test_resume_success_flips_pending_apicall_by_call_id(tmp_path):
    gen = _build_generator(tmp_path)

    await gen.resume_video_async(
        job_id="provider-job-1",
        resource_type="videos",
        resource_id="E1S01",
        task_id="T-1",
    )

    assert len(gen.ledger.resumed) == 1
    call = gen.ledger.resumed[0]
    assert call["call_id"] == 42
    assert call["status"] == "success"
    # The success backfill does not pass cost_amount explicitly, letting the repo auto-calc the actual cost from the ApiCall row fields
    # (equivalent to the generate path's accounting); cost_amount is not among resume_success's backfill arguments
    assert "cost_amount" not in call


@pytest.mark.asyncio
async def test_resume_idempotent_when_finalize_returns_zero(tmp_path, caplog):
    gen = _build_generator(tmp_path)
    gen.ledger._resume_affected = 0

    output_path, version, _, _ = await gen.resume_video_async(
        job_id="provider-job-1",
        resource_type="videos",
        resource_id="E1S01",
        task_id="T-1",
    )

    assert output_path.exists()
    assert version == 1
    assert len(gen.ledger.resumed) == 1


@pytest.mark.asyncio
async def test_resume_expired_flips_pending_to_failed(tmp_path):
    gen = _build_generator(tmp_path)
    expired = ResumeExpiredError(job_id="provider-job-1", provider="openai")
    gen._video_backend = _FakeVideoBackend(raises=expired)

    with pytest.raises(ResumeExpiredError):
        await gen.resume_video_async(
            job_id="provider-job-1",
            resource_type="videos",
            resource_id="E1S01",
            task_id="T-1",
        )

    assert len(gen.ledger.resumed) == 1
    call = gen.ledger.resumed[0]
    assert call["call_id"] == 42
    assert call["status"] == "failed"
    # The expired exception itself is handed to the backfill: encoding the raw failure text and machine code happens inside the ledger; here we only pin the "it was passed" step
    assert call["failure"] is expired


@pytest.mark.asyncio
async def test_resume_other_exception_does_not_finalize(tmp_path):
    """Anything other than ResumeExpiredError (e.g. download timeout) does not flip pending; it is left to the worker's retry mechanism."""
    gen = _build_generator(tmp_path)
    gen._video_backend = _FakeVideoBackend(raises=RuntimeError("network timeout"))

    with pytest.raises(RuntimeError):
        await gen.resume_video_async(
            job_id="provider-job-1",
            resource_type="videos",
            resource_id="E1S01",
            task_id="T-1",
        )

    assert gen.ledger.resumed == [], "非 ResumeExpired 不应 finalize pending"


@pytest.mark.asyncio
async def test_resume_calls_add_version_after_download(tmp_path):
    """After a successful resume, add_version must record the new version, and add_version must happen after backend.resume_video
    (otherwise leftover/old files would be wrongly registered in the versions table). ensure_current_tracked must also not be pre-registered at the start.
    """
    gen = _build_generator(tmp_path)
    probe = _ProbeVideoBackend(gen.versions)
    gen._video_backend = probe

    await gen.resume_video_async(
        job_id="provider-job-1",
        resource_type="videos",
        resource_id="E1S01",
        task_id="T-1",
    )

    # add_version must happen after the download: add_calls is still 0 when entering resume_video
    assert probe.add_calls_at_resume == 0
    assert len(gen.versions.add_calls) == 1
    assert gen.versions.ensure_calls == []


@pytest.mark.asyncio
async def test_resume_after_pre_version_crash_creates_v1(tmp_path):
    """Crash during submit→poll → versions.json empty → after resume downloads the new video, add_version registers v1,
    so the downstream finalize_video_task does not hit IndexError on versions[-1].
    """
    gen = _build_generator(tmp_path, initial_version=0)

    _, version, _, _ = await gen.resume_video_async(
        job_id="provider-job-1",
        resource_type="videos",
        resource_id="E1S01",
        task_id="T-1",
    )

    assert version == 1
    assert len(gen.versions.add_calls) == 1


@pytest.mark.asyncio
async def test_resume_after_version_v1_crash_bumps_to_v2(tmp_path):
    """Overwriting regeneration: versions.json already has v1 and generate crashed before add_version.
    After resume downloads the new video over output_path it must bump to v2 so versions.json matches the disk content;
    otherwise versions={v1} still points at the old record while output_path already holds v2 content, and rollback/history become wrong.
    """
    gen = _build_generator(tmp_path, initial_version=1)

    _, version, _, _ = await gen.resume_video_async(
        job_id="provider-job-1",
        resource_type="videos",
        resource_id="E1S01",
        task_id="T-1",
    )

    assert version == 2, "已有 v1 + 覆盖式重新生成 → 必须登记 v2"
    assert len(gen.versions.add_calls) == 1


@pytest.mark.asyncio
async def test_resume_formal_output_uses_same_staged_version_transaction(tmp_path):
    from lib.artifacts.version_manager import VersionManager

    gen = _build_generator(tmp_path)
    gen.versions = VersionManager(gen.project_path)
    current = gen._get_output_path("reference_videos", "E1U1")
    current.parent.mkdir(parents=True)
    current.write_bytes(b"old-current")

    events = []

    async def _prepare(staged_file, duration_seconds, version_metadata):
        assert await asyncio.to_thread(staged_file.read_bytes) == b"fake-resume-video"
        assert duration_seconds == 8
        events.append("prepared")

    def _commit(*args):
        events.append("committed")
        return select_formal_video(gen)(*args)

    output, version, _, _ = await gen.resume_video_async(
        job_id="provider-job-1",
        resource_type="reference_videos",
        resource_id="E1U1",
        task_id="T-1",
        formal_output=True,
        before_formal_commit=_prepare,
        commit_formal_output=_commit,
        execution_request_digest="d" * 64,
    )

    assert output.read_bytes() == b"fake-resume-video"
    assert version == 2
    history = gen.versions.get_versions("reference_videos", "E1U1")
    assert [item["prompt"] for item in history["versions"]] == ["", ""]
    assert history["versions"][-1]["execution_request_digest"] == "d" * 64
    assert events == ["prepared", "committed"]


@pytest.mark.asyncio
async def test_resume_formal_prepare_failure_archives_paid_history_without_selecting_it(tmp_path):
    from lib.artifacts.version_manager import VersionManager

    gen = _build_generator(tmp_path)
    gen.versions = VersionManager(gen.project_path)
    current = gen._get_output_path("reference_videos", "E1U1")
    current.parent.mkdir(parents=True)
    current.write_bytes(b"old-current")

    async def _fail_prepare(*_args):
        raise RuntimeError("resume paid output validation failed")

    with pytest.raises(RuntimeError, match="resume paid output validation failed"):
        await gen.resume_video_async(
            job_id="provider-job-1",
            resource_type="reference_videos",
            resource_id="E1U1",
            task_id="T-1",
            formal_output=True,
            before_formal_commit=_fail_prepare,
        )

    assert current.read_bytes() == b"old-current"
    history = gen.versions.get_versions("reference_videos", "E1U1")
    assert history["current_version"] == 1
    assert len(history["versions"]) == 2
    assert history["versions"][-1]["is_current"] is False
    assert (gen.project_path / history["versions"][-1]["file"]).read_bytes() == b"fake-resume-video"


@pytest.mark.asyncio
async def test_resume_handles_float_string_duration(tmp_path):
    """When duration_seconds is passed as a float string (e.g. "10.0") it should be parsed as int(10),
    not silently swallowed by try/except into the fallback value 8 (int("10.0") raises ValueError).
    Both add_version and VideoGenerationRequest should receive the normalized int.
    """
    gen = _build_generator(tmp_path, initial_version=1)

    await gen.resume_video_async(
        job_id="provider-job-1",
        resource_type="videos",
        resource_id="E1S01",
        duration_seconds="10.0",
        task_id="T-1",
    )

    assert len(gen.versions.add_calls) == 1
    add_call = gen.versions.add_calls[0]
    assert add_call["duration_seconds"] == 10
    assert isinstance(add_call["duration_seconds"], int)

    backend = gen._video_backend
    assert len(backend.calls) == 1
    _, request = backend.calls[0]
    assert request.duration_seconds == 10
    assert isinstance(request.duration_seconds, int), "归一后类型必须是 int 而非 str/float"


@pytest.mark.asyncio
async def test_resume_passes_usage_tokens_to_finalize(tmp_path):
    """Ark video is billed by usage_tokens, and defaulting to 0 would make the cost always 0;
    the resume path must pass the usage_tokens returned by backend.resume_video through to finalize_pending_by_call_id,
    equivalent to the generate path's finish_call(..., usage_tokens=...) accounting.
    """

    class _ArkLikeResult:
        def __init__(self) -> None:
            self.video_uri = "video-uri-resume"
            self.usage_tokens = 12345
            self.generate_audio = True
            self.duration_seconds = 8
            self.seed = None
            self.provenance = None
            self.warnings = ()

    class _ArkLikeBackend:
        name = "ark"
        model = "doubao-seedance-1-0-pro"

        def __init__(self) -> None:
            self.calls: list[Any] = []

        async def generate(self, request):
            raise AssertionError("generate 不应被 resume 路径调用")

        async def resume_video(self, job_id, request):
            self.calls.append((job_id, request))
            await write_backend_output(request.output_path, b"fake-resume-video")
            return _ArkLikeResult()

    gen = _build_generator(tmp_path)
    gen._video_backend = _ArkLikeBackend()

    await gen.resume_video_async(
        job_id="provider-job-1",
        resource_type="videos",
        resource_id="E1S01",
        task_id="T-1",
    )

    assert len(gen.ledger.resumed) == 1
    call = gen.ledger.resumed[0]
    assert call["call_id"] == 42
    assert call["status"] == "success"
    assert call["result"].usage_tokens == 12345, "backend 结果对象必须递交，usage_tokens 由 ledger 分发透传"


@pytest.mark.asyncio
async def test_resume_without_settleable_call_row_warns_does_not_crash(tmp_path, caplog):
    """No pending call row found by task_id → resume still succeeds, with only a warning."""
    gen = _build_generator(tmp_path)
    gen.ledger = _FakeLedger(pending_call_id=None)

    output_path, version, _, _ = await gen.resume_video_async(
        job_id="provider-job-1",
        resource_type="videos",
        resource_id="E1S01",
        task_id="T-1",
    )

    assert output_path.exists()
    assert version == 1
    assert gen.ledger.resumed == [], "反查不到调用行时不应 finalize"


@pytest.mark.asyncio
async def test_resume_looks_up_settleable_call_by_task_id(tmp_path):
    """The call row is looked up by task identity rather than passed through by the caller; task and call have a single source of truth, api_calls.task_id."""
    gen = _build_generator(tmp_path)

    await gen.resume_video_async(
        job_id="provider-job-1",
        resource_type="videos",
        resource_id="E1S01",
        task_id="T-1",
    )

    assert gen.ledger.lookups == ["T-1"]
    assert gen.ledger.resumed[0]["call_id"] == 42


class _FailingResumeLedger(_FakeLedger):
    """Simulates the case where the resume backfill (finalize) itself fails."""

    def __init__(self, *, exc: Exception) -> None:
        super().__init__()
        self._exc = exc

    async def resume_success(
        self, *, call_id: int, result: Any, usage: Any = None, service_tier: str = "default"
    ) -> int:
        self.resumed.append({"status": "success", "call_id": call_id})
        raise self._exc

    async def resume_failed(self, *, call_id: int, failure: BaseException | str | None = None) -> int:
        self.resumed.append({"status": "failed", "call_id": call_id, "failure": failure})
        raise self._exc


@pytest.mark.asyncio
async def test_resume_success_propagates_finalize_exception(tmp_path):
    """An exception from finalize_pending_by_call_id(success) must bubble up and not be swallowed.

    Swallowing it would leave the corresponding ApiCall stuck in pending forever (the success branch has no later retry,
    and the expired branch is terminal), leaving a permanent gap in usage reports and backfill. Fail fast
    and let the worker's finally mark_failed act as the fallback.
    """
    gen = _build_generator(tmp_path)
    gen.ledger = _FailingResumeLedger(exc=RuntimeError("db down"))

    with pytest.raises(RuntimeError, match="db down"):
        await gen.resume_video_async(
            job_id="provider-job-1",
            resource_type="videos",
            resource_id="E1S01",
            task_id="T-1",
        )

    assert len(gen.ledger.resumed) == 1


@pytest.mark.asyncio
async def test_resume_formal_output_cleans_staging_when_finalize_fails(tmp_path):
    from lib.artifacts.version_manager import VersionManager

    gen = _build_generator(tmp_path)
    gen.versions = VersionManager(gen.project_path)
    gen.ledger = _FailingResumeLedger(exc=RuntimeError("db down"))
    current = gen._get_output_path("reference_videos", "E1U1")
    current.parent.mkdir(parents=True)
    current.write_bytes(b"old-current")

    with pytest.raises(RuntimeError, match="db down"):
        await gen.resume_video_async(
            job_id="provider-job-1",
            resource_type="reference_videos",
            resource_id="E1U1",
            task_id="T-1",
            formal_output=True,
        )

    assert current.read_bytes() == b"old-current"
    assert list(current.parent.glob(".E1U1.*.mp4")) == []


@pytest.mark.asyncio
async def test_resume_expired_propagates_finalize_exception(tmp_path):
    """The ResumeExpiredError branch likewise must not swallow the finalize exception: let the worker's finally mark it
    failed as a fallback, so the ApiCall does not stay stuck in pending forever.
    """
    gen = _build_generator(tmp_path)
    gen._video_backend = _FakeVideoBackend(raises=ResumeExpiredError(job_id="provider-job-1", provider="openai"))
    gen.ledger = _FailingResumeLedger(exc=RuntimeError("db down"))

    # The RuntimeError raised by finalize should override the ResumeExpiredError that would otherwise propagate
    with pytest.raises(RuntimeError, match="db down"):
        await gen.resume_video_async(
            job_id="provider-job-1",
            resource_type="videos",
            resource_id="E1S01",
            task_id="T-1",
        )

    assert len(gen.ledger.resumed) == 1


@pytest.mark.asyncio
async def test_resume_expired_cleans_formal_staging_when_finalize_fails(tmp_path):
    from lib.artifacts.version_manager import VersionManager

    class _WriteThenExpireBackend(_FakeVideoBackend):
        async def resume_video(self, job_id, request):
            await write_backend_output(request.output_path, b"partial-download")
            raise ResumeExpiredError(job_id=job_id, provider="openai")

    gen = _build_generator(tmp_path)
    gen.versions = VersionManager(gen.project_path)
    gen._video_backend = _WriteThenExpireBackend()
    gen.ledger = _FailingResumeLedger(exc=RuntimeError("db down"))
    current = gen._get_output_path("reference_videos", "E1U1")
    current.parent.mkdir(parents=True)
    current.write_bytes(b"old-current")

    with pytest.raises(RuntimeError, match="db down"):
        await gen.resume_video_async(
            job_id="provider-job-1",
            resource_type="reference_videos",
            resource_id="E1U1",
            task_id="T-1",
            formal_output=True,
        )

    assert current.read_bytes() == b"old-current"
    assert list(current.parent.glob(".E1U1.*.mp4")) == []


@pytest.mark.asyncio
async def test_resume_cancellation_cleans_partial_formal_staging(tmp_path):
    from lib.artifacts.version_manager import VersionManager

    class _WriteThenCancelBackend(_FakeVideoBackend):
        async def resume_video(self, job_id, request):
            await write_backend_output(request.output_path, b"partial-download")
            raise asyncio.CancelledError

    gen = _build_generator(tmp_path)
    gen.versions = VersionManager(gen.project_path)
    gen._video_backend = _WriteThenCancelBackend()
    current = gen._get_output_path("reference_videos", "E1U1")
    current.parent.mkdir(parents=True)
    current.write_bytes(b"old-current")

    with pytest.raises(asyncio.CancelledError):
        await gen.resume_video_async(
            job_id="provider-job-1",
            resource_type="reference_videos",
            resource_id="E1U1",
            task_id="T-1",
            formal_output=True,
        )

    assert current.read_bytes() == b"old-current"
    assert list(current.parent.glob(".E1U1.*.mp4")) == []


@pytest.mark.asyncio
async def test_resume_passes_generate_audio_to_finalize(tmp_path):
    """A provider may degrade/turn off audio after submit; resume must pass the generate_audio returned by the backend
    through to finalize_pending_by_call_id, so the cost does not reuse the requested value and bill wrongly
    (equivalent to the generate path's finish_call(generate_audio=result.generate_audio)).
    """

    class _AudioDowngradeResult:
        def __init__(self) -> None:
            self.video_uri = "video-uri-resume"
            self.usage_tokens = 1234
            self.generate_audio = False
            self.duration_seconds = 8
            self.seed = None
            self.provenance = None
            self.warnings = ()

    class _AudioDowngradeBackend:
        name = "fake"
        model = "video-model"

        def __init__(self) -> None:
            self.calls: list[Any] = []

        async def generate(self, request):
            raise AssertionError("generate 不应被 resume 路径调用")

        async def resume_video(self, job_id, request):
            self.calls.append((job_id, request))
            await write_backend_output(request.output_path, b"fake-resume-video")
            return _AudioDowngradeResult()

    gen = _build_generator(tmp_path)
    gen._video_backend = _AudioDowngradeBackend()

    await gen.resume_video_async(
        job_id="provider-job-1",
        resource_type="videos",
        resource_id="E1S01",
        task_id="T-1",
    )

    assert len(gen.ledger.resumed) == 1
    call = gen.ledger.resumed[0]
    assert call["result"].generate_audio is False, "backend 结果对象必须递交，generate_audio 由 ledger 分发透传"


@pytest.mark.asyncio
async def test_resume_passes_billed_duration_to_finalize(tmp_path):
    """DashScope's resume and generate share the same poll; result.duration_seconds may be
    the actual billed duration including the input reference video's length; resume must pass it through to finalize_pending_by_call_id,
    equivalent to the generate path's finish_call(billed_duration_seconds=...) accounting.
    """

    class _BilledDurationResult:
        def __init__(self) -> None:
            self.video_uri = "video-uri-resume"
            self.usage_tokens = 0
            self.generate_audio = True
            self.duration_seconds = 15
            self.seed = None
            self.provenance = None
            self.warnings = ()

    class _BilledDurationBackend:
        name = "dashscope"
        model = "wan2.7-r2v"

        def __init__(self) -> None:
            self.calls: list[Any] = []

        async def generate(self, request):
            raise AssertionError("generate 不应被 resume 路径调用")

        async def resume_video(self, job_id, request):
            self.calls.append((job_id, request))
            await write_backend_output(request.output_path, b"fake-resume-video")
            return _BilledDurationResult()

    gen = _build_generator(tmp_path)
    gen._video_backend = _BilledDurationBackend()

    await gen.resume_video_async(
        job_id="provider-job-1",
        resource_type="videos",
        resource_id="E1S01",
        duration_seconds="8",
        task_id="T-1",
    )

    assert len(gen.ledger.resumed) == 1
    call = gen.ledger.resumed[0]
    assert call["result"].duration_seconds == 15, "backend 结果对象必须递交，实际计费时长由 ledger 分发透传"


@pytest.mark.asyncio
async def test_resume_forwards_submitted_base_url_to_request(tmp_path):
    """The domain used at submit goes into the request handed to the backend, and not into the version metadata.

    It is a replay value fed to backend polling; mixing it into versions.json would record a connection parameter as a version attribute.
    """
    gen = _build_generator(tmp_path)
    backend = gen._video_backend

    await gen.resume_video_async(
        job_id="provider-job-1",
        resource_type="videos",
        resource_id="E1S01",
        task_id="T-1",
        submitted_base_url="https://maas-a.example.com/ws-1/api/v1",
    )

    _, request = backend.calls[0]
    assert request.submitted_base_url == "https://maas-a.example.com/ws-1/api/v1"
    assert all("submitted_base_url" not in kwargs for kwargs in gen.versions.add_calls)


@pytest.mark.asyncio
async def test_resume_records_the_actual_seed_and_provenance_like_a_first_run(tmp_path):
    """The version metadata written for the same task before and after a restart must be the same.

    The rest of the metadata is finalized before submit, while the actual seed and the fingerprint of the actual workflow only exist once the
    backend finishes; merging them only on the first-run path would make "which seed this version used" depend on when the process restarted.
    """
    gen = _build_generator(tmp_path)
    gen._video_backend = _FakeVideoBackend(result=_FakeVideoResult(seed=4242, provenance={"workflow_sha256": "abc123"}))

    await gen.resume_video_async(
        job_id="provider-job-1",
        resource_type="videos",
        resource_id="E1S01",
        task_id="T-1",
        seed=7,
    )

    recorded = gen.versions.add_calls[-1]
    assert recorded["seed"] == 4242
    assert recorded["workflow_sha256"] == "abc123"


@pytest.mark.asyncio
async def test_resume_hands_backend_warnings_to_the_caller(tmp_path):
    """Hints produced during a resume go through the same channel as the first run; otherwise only first-run users would see them."""
    warning = {"key": "comfyui_multiple_outputs", "params": {"count": 2, "filename": "final.mp4"}}
    gen = _build_generator(tmp_path)
    gen._video_backend = _FakeVideoBackend(result=_FakeVideoResult(warnings=(warning,)))
    collected: list[dict[str, Any]] = []

    await gen.resume_video_async(
        job_id="provider-job-1",
        resource_type="videos",
        resource_id="E1S01",
        task_id="T-1",
        warnings=collected,
    )

    assert collected == [warning]


@pytest.mark.parametrize(
    ("frozen", "current", "expected"),
    [("always_off", "always_on", False), ("always_on", "always_off", True), (None, "always_off", True)],
)
async def test_resume_uses_frozen_route_audio_after_model_override_changes(tmp_path, frozen, current, expected):
    from arcreel_market_core.video_backend_contract import VideoAudioMode, VideoCapabilities, VideoGenerationResult
    from lib.custom_provider.backends import CustomVideoBackend

    gen = _build_generator(tmp_path)
    delegate = _FakeVideoBackend(
        result=VideoGenerationResult(
            video_path=tmp_path / "resumed.mp4",
            provider="custom-1",
            model="m",
            duration_seconds=8,
            generate_audio=True,
        )
    )
    gen._video_backend = CustomVideoBackend(
        provider_id="custom-1",
        delegate=delegate,
        model="m",
        video_capabilities=VideoCapabilities(audio_track=VideoAudioMode(current)),
    )
    await gen.resume_video_async(
        job_id="provider-job-1",
        resource_type="reference_videos",
        resource_id="E1U1",
        task_id="T-1",
        generate_audio=True,
        audio_track=VideoAudioMode(frozen) if frozen is not None else None,
    )
    assert gen.ledger.resumed[0]["result"].generate_audio is expected
    assert gen.ledger.resumed[0]["usage"].dimensions["audio"] is expected
    assert all("audio_track" not in kwargs for kwargs in gen.versions.add_calls)
