"""Accounting characterization test matrix: behavior lock on how the five channels write to the DB.

Driven through the generators' public methods + fake backends (Protocol implementations returning controllable
results / raising controllable exceptions) + a real in-memory SQLite DB + a frozen clock, it locks field by field
how the accounting chain (Ledger -> UsageRepository -> settlement -> catalog price-list pricing) writes rows: nothing
inside the chain is mocked, the whole ApiCall row is asserted, and any unexpected change in what accounting writes
fails right here.

The five channels (per-turn accounting of Agent sessions is in
``tests/integration/server/agent_runtime/test_session_manager_usage_billing.py``):
- image / audio / video / text generation brackets (public methods of MediaGenerator / TextGenerator)
- resume back-billing (MediaGenerator.resume_video_async: success and expired-failure branches + pending idempotency guard)

Time fields: usage_repo's utc_now is replaced by a stepping clock (advances 5 seconds per read), so
started_at / finished_at can be asserted exactly. SQLite reads DateTime(timezone=True) back as naive
datetime; in cross-session finish/finalize the naive side gets a UTC tzinfo before subtracting it from
aware(finished_at), and duration_ms is written back from the real step (a single start->finish is 5000ms)
(also the real duration under PostgreSQL, no divergence). created_at / updated_at are bound by ORM column
defaults to the real clock and carry no accounting meaning; they are only asserted to be datetime.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from arcreel_catalog_core import CatalogEntry, ImageFacts, Meter, PriceRow, PriceTable, TextFacts, VideoFacts
from arcreel_market_core.video_backend_contract import (
    ResumeExpiredError,
    VideoCapabilities,
    VideoGenerationRequest,
    VideoGenerationResult,
)
from lib.backends.audio_backends.base import AudioCapability, AudioSynthesisRequest, AudioSynthesisResult
from lib.backends.image_backends.base import (
    ImageCapability,
    ImageGenerationRequest,
    ImageGenerationResult,
    ImageRequestFacts,
    per_image_usage,
)
from lib.backends.image_backends.gemini import GeminiImageBackend
from lib.backends.providers import CallPurpose
from lib.backends.text_backends.base import (
    TextCapability,
    TextGenerationRequest,
    TextGenerationResult,
    prompt_json_fallback,
)
from lib.backends.text_generator import TextGenerator
from lib.backends.video_backends.gemini import GeminiVideoBackend
from lib.billing.ledger import Ledger
from lib.billing.metering import Usage
from lib.billing.multipliers import set_provider_multiplier
from lib.config.resolver import ConfigResolver
from lib.db.models.api_call import ApiCall
from lib.db.models.custom_provider import CustomProvider, CustomProviderModel
from lib.db.repositories.usage_repo import SettlementInput, UsageRepository
from lib.generation.media_generator import MediaGenerator
from tests.catalog_support import catalog_of, install_catalog
from tests.fakes import FakeConfigResolver, write_backend_output, write_generation_targets

# 冻结时钟：写入侧（usage_repo.utc_now）是 aware datetime，SQLite 回读为 naive。

_T0_AWARE = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
_CLOCK_STEP = timedelta(seconds=5)
# ApiCall row read-back form (naive): T0 = started_at, T1 = finished_at of the finish/finalize that follows right after.
T0 = _T0_AWARE.replace(tzinfo=None)
T1 = T0 + _CLOCK_STEP


class _SteppingClock:
    """Deterministic clock that advances a fixed step on every read."""

    def __init__(self) -> None:
        self._now = _T0_AWARE

    def __call__(self) -> datetime:
        current = self._now
        self._now += _CLOCK_STEP
        return current


@pytest.fixture
def frozen_clock(monkeypatch: pytest.MonkeyPatch) -> _SteppingClock:
    clock = _SteppingClock()
    monkeypatch.setattr("lib.db.repositories.usage_repo.utc_now", clock)
    return clock


@dataclass
class _AccountingDb:
    engine: AsyncEngine
    factory: async_sessionmaker

    async def fetch_rows(self) -> list[dict[str, Any]]:
        """Fetch all ApiCall rows in ascending id order as whole-row snapshots (every table column).

        New columns enter the snapshot automatically and make the existing expected dicts mismatch -- the behavior
        lock does this on purpose, forcing the matrix to be updated consciously as the schema evolves.
        """
        async with self.factory() as session:
            result = await session.execute(select(ApiCall).order_by(ApiCall.id))
            return [
                {column.key: getattr(row, column.key) for column in ApiCall.__table__.columns}
                for row in result.scalars().all()
            ]

    async def fetch_only_row(self) -> dict[str, Any]:
        rows = await self.fetch_rows()
        assert len(rows) == 1, f"期望恰好 1 行 ApiCall，实际 {len(rows)} 行"
        return rows[0]


@pytest.fixture
async def acct(frozen_clock: _SteppingClock, db_engine: AsyncEngine, db_factory) -> Any:
    return _AccountingDb(engine=db_engine, factory=db_factory)


def _assert_full_row(actual: dict[str, Any], expected: dict[str, Any]) -> None:
    """Whole-row assertion: created_at / updated_at only need to be datetime; all other columns compared exactly field by field."""
    actual = dict(actual)
    for column in ("created_at", "updated_at"):
        value = actual.pop(column)
        assert isinstance(value, datetime), f"{column} 应为 datetime"
    assert actual == expected


def _expected_row(**overrides: Any) -> dict[str, Any]:
    """Expected ApiCall whole-row baseline: success, zero cost, default user, all token columns empty."""
    row: dict[str, Any] = {
        "id": 1,
        "user_id": "default",
        "project_name": "demo",
        "call_type": "image",
        "model": "",
        "prompt": None,
        "resolution": None,
        "duration_seconds": None,
        "aspect_ratio": None,
        "generate_audio": None,
        "status": "success",
        "error_message": None,
        "error_code": None,
        "error_params": None,
        "output_path": None,
        "segment_id": None,
        "task_id": None,
        "purpose": None,
        "session_id": None,
        # No task and no client scope in these direct ledger calls. / 这些直接的记账调用没有任务，也不在客户端作用域内。
        "client": None,
        "inputs": None,
        "started_at": T0,
        "finished_at": T1,
        # A single start->finish advances the stepping clock by one tick (5s); see the module docstring.
        "duration_ms": 5000,
        "retry_count": 0,
        "cost_amount": 0.0,
        "currency": "USD",
        "provider": "gemini",
        "usage_tokens": None,
        "input_tokens": None,
        "output_tokens": None,
        "image_input_tokens": None,
        "image_output_tokens": None,
        "text_input_tokens": None,
        "text_output_tokens": None,
        "last_provider_response": None,
        "unpriced_reason": None,
        "cache_read_tokens": None,
        "cache_write_5m_tokens": None,
        "cache_write_1h_tokens": None,
    }
    row.update(overrides)
    return row


def _expected_pending_row(**overrides: Any) -> dict[str, Any]:
    """A row not yet finalized after start_call: no finished_at / duration_ms; cost columns at server defaults."""
    return _expected_row(
        status="pending",
        finished_at=None,
        duration_ms=None,
        **overrides,
    )


_PNG_BYTES = b"\x89PNG\r\n\x1a\nfake"


class _FakeImageBackend:
    def __init__(
        self,
        *,
        provider: str,
        model: str,
        result_fields: dict[str, Any] | None = None,
        error: BaseException | None = None,
        usage_from_request: Callable[[ImageGenerationRequest], Usage] | None = None,
    ) -> None:
        self._provider = provider
        self._model = model
        self._result_fields = result_fields or {}
        self._error = error
        self._usage_from_request = usage_from_request

    @property
    def name(self) -> str:
        return self._provider

    @property
    def model(self) -> str:
        return self._model

    @property
    def capabilities(self) -> set[ImageCapability]:
        return {ImageCapability.TEXT_TO_IMAGE, ImageCapability.IMAGE_TO_IMAGE}

    async def generate(self, request: ImageGenerationRequest) -> ImageGenerationResult:
        if self._error is not None:
            raise self._error
        await write_backend_output(request.output_path, _PNG_BYTES)
        usage = self._usage_from_request(request) if self._usage_from_request is not None else None
        return ImageGenerationResult(
            image_path=request.output_path,
            provider=self._provider,
            model=self._model,
            usage=usage,
            **self._result_fields,
        )


class _FakeAudioBackend:
    def __init__(
        self,
        *,
        provider: str,
        model: str,
        error: BaseException | None = None,
        input_tokens: int | None = None,
        audio_output_tokens: int | None = None,
    ) -> None:
        self._provider = provider
        self._model = model
        self._input_tokens = input_tokens
        self._audio_output_tokens = audio_output_tokens
        self._error = error

    @property
    def name(self) -> str:
        return self._provider

    @property
    def model(self) -> str:
        return self._model

    @property
    def capabilities(self) -> set[AudioCapability]:
        return {AudioCapability.TEXT_TO_SPEECH}

    async def synthesize(self, request: AudioSynthesisRequest) -> AudioSynthesisResult:
        if self._error is not None:
            raise self._error
        await write_backend_output(request.output_path, b"fake-wav")
        return AudioSynthesisResult(
            provider=self._provider,
            model=self._model,
            text=request.text,
            output_path=request.output_path,
            input_tokens=self._input_tokens,
            audio_output_tokens=self._audio_output_tokens,
        )


class _FakeVideoBackend:
    def __init__(
        self,
        *,
        provider: str,
        model: str,
        result_fields: dict[str, Any] | None = None,
        error: BaseException | None = None,
        resume_error: BaseException | None = None,
        metered: Callable[[VideoGenerationRequest, VideoGenerationResult | None], Usage] | None = None,
    ) -> None:
        self._provider = provider
        self._model = model
        # duration_seconds in result_fields simulates the actual billed duration reported by the provider;
        # by default it echoes the requested duration (most backends behave this way).
        self._result_fields = result_fields or {}
        self._error = error
        self._resume_error = resume_error
        # Built-in call channels report metering via the usage contract (``metered_usage``); if not given, simulates a channel that does not declare it.
        if metered is not None:
            self.metered_usage = lambda _model, request, result=None, *, entry=None: metered(request, result)

    @property
    def name(self) -> str:
        return self._provider

    @property
    def model(self) -> str:
        return self._model

    @property
    def video_capabilities(self) -> VideoCapabilities:
        return VideoCapabilities()

    async def _build_result(self, request: VideoGenerationRequest) -> VideoGenerationResult:
        await write_backend_output(request.output_path, b"fake-mp4")
        fields = {
            "duration_seconds": request.duration_seconds,
            "video_uri": "fake-video-uri",
            "usage_tokens": None,
            "generate_audio": request.generate_audio,
            **self._result_fields,
        }
        return VideoGenerationResult(
            video_path=request.output_path,
            provider=self._provider,
            model=self._model,
            **fields,
        )

    async def generate(self, request: VideoGenerationRequest) -> VideoGenerationResult:
        if self._error is not None:
            raise self._error
        return await self._build_result(request)

    async def resume_video(self, job_id: str, request: VideoGenerationRequest) -> VideoGenerationResult:
        if self._resume_error is not None:
            raise self._resume_error
        return await self._build_result(request)


class _FakeTextBackend:
    def __init__(
        self,
        *,
        provider: str,
        model: str,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        error: BaseException | None = None,
        **cache_tokens: int,
    ) -> None:
        self._provider = provider
        self._model = model
        self._input_tokens = input_tokens
        self._output_tokens = output_tokens
        self._cache_tokens = cache_tokens
        self._error = error

    @property
    def name(self) -> str:
        return self._provider

    @property
    def model(self) -> str:
        return self._model

    @property
    def capabilities(self) -> set[TextCapability]:
        return set()

    async def generate(self, request: TextGenerationRequest) -> TextGenerationResult:
        if self._error is not None:
            raise self._error
        return TextGenerationResult(
            text="ok",
            provider=self._provider,
            model=self._model,
            input_tokens=self._input_tokens,
            output_tokens=self._output_tokens,
            **self._cache_tokens,
        )


def _media_generator(
    tmp_path: Path,
    db: _AccountingDb,
    *,
    image_backend: _FakeImageBackend | None = None,
    video_backend: _FakeVideoBackend | None = None,
    audio_backend: _FakeAudioBackend | None = None,
    image_provider_id: str | None = None,
    video_provider_id: str | None = None,
    audio_provider_id: str | None = None,
) -> MediaGenerator:
    project_path = tmp_path / "projects" / "demo"
    project_path.mkdir(parents=True, exist_ok=True)
    # Paired invariant: if backend is present, provider_id is present. On the media side the real backend.name equals the resolver id
    # (gemini-aistudio/ark/dashscope), so backend.name is the default to keep the matrix unchanged; the reverse-lock test explicitly
    # passes a different value to prove accounting takes provider_id, not name.
    gen = MediaGenerator(
        project_path,
        image_backend=image_backend,
        video_backend=video_backend,
        audio_backend=audio_backend,
        config_resolver=cast(ConfigResolver, FakeConfigResolver()),
        image_provider_id=image_provider_id or (image_backend.name if image_backend else None),
        video_provider_id=video_provider_id or (video_backend.name if video_backend else None),
        audio_provider_id=audio_provider_id or (audio_backend.name if audio_backend else None),
    )
    # The only wiring replacement: point the accounting sink at the test in-memory DB. The chain itself (ledger->repo->settlement->pricing) is all real.
    gen.ledger = Ledger(session_factory=db.factory)
    return gen


class TestImageChannel:
    async def test_success_auto_billing_full_row(self, tmp_path: Path, acct: _AccountingDb) -> None:
        gen = _media_generator(
            tmp_path,
            acct,
            image_backend=_FakeImageBackend(
                provider="gemini-aistudio",
                model="gemini-3-pro-image",
                result_fields={"usage_tokens": 8},
                usage_from_request=lambda request: GeminiImageBackend.estimate_usage(
                    ImageRequestFacts(
                        model="gemini-3-pro-image", aspect_ratio=request.aspect_ratio, image_size=request.image_size
                    )
                ),
            ),
        )

        await gen.generate_image_async(
            prompt="图" * 700, resource_type="characters", resource_id="婉儿", image_size="2K", task_id="T-1"
        )

        _assert_full_row(
            await acct.fetch_only_row(),
            _expected_row(
                purpose="generation_task",
                call_type="image",
                model="gemini-3-pro-image",
                provider="gemini-aistudio",
                prompt="图" * 700,
                task_id="T-1",
                resolution="2K",
                aspect_ratio="9:16",
                output_path="characters/婉儿.png",
                cost_amount=pytest.approx(0.134),
                usage_tokens=8,
            ),
        )

    async def test_openai_token_sum_semantics_and_storyboard_segment(self, tmp_path: Path, acct: _AccountingDb) -> None:
        gen = _media_generator(
            tmp_path,
            acct,
            image_backend=_FakeImageBackend(
                provider="openai",
                model="gpt-image-2",
                result_fields={
                    "image_input_tokens": 100_000,
                    "image_output_tokens": 200_000,
                    "text_input_tokens": 50_000,
                    "text_output_tokens": 10_000,
                },
                usage_from_request=lambda _request: Usage(
                    quantities={
                        "uncached_input_tokens": 50_000,
                        "uncached_image_input_tokens": 100_000,
                        "image_output_tokens": 200_000,
                        "output_tokens": 10_000,
                    },
                    dimensions={"resolution": "1024x1536", "quality": "medium"},
                ),
            ),
        )

        await gen.generate_image_async(prompt="p", resource_type="storyboards", resource_id="E1S01")

        # input/output_tokens carry the summed meaning of image_* + text_*; storyboards resources record segment_id.
        _assert_full_row(
            await acct.fetch_only_row(),
            _expected_row(
                purpose="generation_task",
                call_type="image",
                model="gpt-image-2",
                provider="openai",
                prompt="p",
                aspect_ratio="9:16",
                segment_id="E1S01",
                output_path="storyboards/scene_E1S01.png",
                cost_amount=pytest.approx(7.05),
                input_tokens=150_000,
                output_tokens=210_000,
                image_input_tokens=100_000,
                image_output_tokens=200_000,
                text_input_tokens=50_000,
                text_output_tokens=10_000,
            ),
        )

    @pytest.mark.parametrize(("image_size", "expected_cost"), [("4K", 0.24), ("2K", 0.134), (None, 0.134)])
    async def test_builtin_call_priced_by_resolution_sent_in_request(
        self, tmp_path: Path, acct: _AccountingDb, image_size: str | None, expected_cost: float
    ) -> None:
        # The call channel reports resolution from the request's image_size (same function as GeminiImageBackend) and the unit price
        # follows that tier; with no resolution sent, the price list's default tier (1K) applies.
        gen = _media_generator(
            tmp_path,
            acct,
            image_backend=_FakeImageBackend(
                provider="gemini-aistudio",
                model="gemini-3-pro-image",
                usage_from_request=lambda request: GeminiImageBackend.estimate_usage(
                    ImageRequestFacts(
                        model="gemini-3-pro-image", aspect_ratio=request.aspect_ratio, image_size=request.image_size
                    )
                ),
            ),
        )

        await gen.generate_image_async(
            prompt="p", resource_type="characters", resource_id="婉儿", image_size=image_size
        )

        _assert_full_row(
            await acct.fetch_only_row(),
            _expected_row(
                purpose="generation_task",
                call_type="image",
                model="gemini-3-pro-image",
                provider="gemini-aistudio",
                prompt="p",
                resolution=image_size,
                aspect_ratio="9:16",
                output_path="characters/婉儿.png",
                cost_amount=pytest.approx(expected_cost),
            ),
        )

    async def test_builtin_openai_tokens_priced_from_catalog(self, tmp_path: Path, acct: _AccountingDb) -> None:
        gen = _media_generator(
            tmp_path,
            acct,
            image_backend=_FakeImageBackend(
                provider="openai",
                model="gpt-image-2",
                usage_from_request=lambda _request: Usage(
                    quantities={
                        "uncached_input_tokens": 1_000,
                        "uncached_image_input_tokens": 2_000,
                        "image_output_tokens": 1_756,
                    },
                    dimensions={"resolution": "1024x1024", "quality": "medium"},
                ),
            ),
        )

        await gen.generate_image_async(prompt="p", resource_type="characters", resource_id="婉儿", image_size="1K")

        row = await acct.fetch_only_row()
        assert row["cost_amount"] == pytest.approx((1_000 * 5 + 2_000 * 8 + 1_756 * 30) / 1_000_000)
        assert row["unpriced_reason"] is None

    async def test_reference_images_absent_from_per_image_price_table_are_not_billed(
        self, tmp_path: Path, acct: _AccountingDb, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        entry = CatalogEntry(
            maker="acme",
            name="pic",
            media_type="image",
            display_name="pic",
            facts=ImageFacts(text_to_image=True, image_to_image=True),
            price=PriceTable(currency="USD", meters=(_meter("output_images", ({}, 0.04)),)),
        )
        install_catalog(monkeypatch, catalog_of((entry,), {"openai": ("acme/pic",)}))
        gen = _media_generator(
            tmp_path,
            acct,
            image_backend=_FakeImageBackend(
                provider="openai",
                model="pic",
                usage_from_request=lambda _request: per_image_usage(output_images=1, input_images=3),
            ),
        )

        await gen.generate_image_async(prompt="p", resource_type="characters", resource_id="婉儿")

        # Image-to-image reports the reference image count honestly, but the price list has no per-reference-image price: the vendor
        # does not charge for it, so it is not billed; pricing is by output image count only.
        row = await acct.fetch_only_row()
        assert row["cost_amount"] == pytest.approx(0.04)
        assert row["unpriced_reason"] is None

    async def test_openai_without_usage_is_unpriced(self, tmp_path: Path, acct: _AccountingDb) -> None:
        # When the OpenAI image channel gets no usage it reports only the output image count (fallback of
        # OpenAIImageBackend._save_and_return); gpt-image-2 is priced per token, so none of the price list's metered items
        # has usage, the whole call is recorded as unpriced and not billed on estimated tokens.
        gen = _media_generator(
            tmp_path,
            acct,
            image_backend=_FakeImageBackend(
                provider="openai",
                model="gpt-image-2",
                usage_from_request=lambda _request: per_image_usage(
                    output_images=1, input_images=None, dimensions={"resolution": "1024x1024", "quality": "medium"}
                ),
            ),
        )

        await gen.generate_image_async(prompt="p", resource_type="characters", resource_id="婉儿", image_size="1K")

        row = await acct.fetch_only_row()
        assert row["cost_amount"] is None
        assert row["unpriced_reason"] == "missing_rate"

    async def test_failure_flips_failed_with_truncated_error(self, tmp_path: Path, acct: _AccountingDb) -> None:
        gen = _media_generator(
            tmp_path,
            acct,
            image_backend=_FakeImageBackend(
                provider="gemini",
                model="gemini-3-pro-image",
                error=ValueError("x" * 600),
            ),
        )

        with pytest.raises(ValueError, match="x" * 600):
            await gen.generate_image_async(prompt="p", resource_type="characters", resource_id="婉儿")

        _assert_full_row(
            await acct.fetch_only_row(),
            _expected_row(
                purpose="generation_task",
                call_type="image",
                model="gemini-3-pro-image",
                prompt="p",
                aspect_ratio="9:16",
                status="failed",
                error_message="x" * 500,
            ),
        )

    async def test_cancellation_settles_cancelled_and_reraises(self, tmp_path: Path, acct: _AccountingDb) -> None:
        gen = _media_generator(
            tmp_path,
            acct,
            image_backend=_FakeImageBackend(
                provider="gemini",
                model="gemini-3-pro-image",
                error=asyncio.CancelledError(),
            ),
        )

        with pytest.raises(asyncio.CancelledError):
            await gen.generate_image_async(prompt="p", resource_type="characters", resource_id="婉儿")

        # CancelledError settles as cancelled (zero cost) and is re-raised: no pending left, not counted as a failure.
        _assert_full_row(
            await acct.fetch_only_row(),
            _expected_row(
                purpose="generation_task",
                call_type="image",
                model="gemini-3-pro-image",
                prompt="p",
                aspect_ratio="9:16",
                status="cancelled",
            ),
        )


class TestAudioChannel:
    async def test_chinese_tts_counts_each_han_character_twice(self, tmp_path: Path, acct: _AccountingDb) -> None:
        gen = _media_generator(
            tmp_path,
            acct,
            audio_backend=_FakeAudioBackend(provider="dashscope", model="qwen3-tts-flash"),
        )
        text = "念" * 6000 + "a" * 3000
        write_generation_targets(gen.project_path, segments=("E1S01",))

        await gen.generate_audio_async(text=text, resource_id="E1S01", voice="Cherry", task_id="T-1")

        # The entry's character-count metered item has "Han character counts 2": 6000 x 2 + 3000 = 15000 characters, at 0.8 CNY per
        # 10k characters = 1.2; usage_tokens records the raw character count.
        _assert_full_row(
            await acct.fetch_only_row(),
            _expected_row(
                purpose="generation_task",
                call_type="audio",
                model="qwen3-tts-flash",
                provider="dashscope",
                prompt=text,
                task_id="T-1",
                segment_id="E1S01",
                inputs={"voice": "Cherry", "parameters": {"language_type": "Chinese"}},
                output_path="audio/segment_E1S01.wav",
                cost_amount=pytest.approx(1.2),
                currency="CNY",
                usage_tokens=9000,
            ),
        )

    async def test_failure_flips_failed(self, tmp_path: Path, acct: _AccountingDb) -> None:
        gen = _media_generator(
            tmp_path,
            acct,
            audio_backend=_FakeAudioBackend(
                provider="dashscope", model="qwen3-tts-flash", error=RuntimeError("tts down")
            ),
        )

        with pytest.raises(RuntimeError):
            await gen.generate_audio_async(text="t", resource_id="E1S01", voice="Cherry")

        _assert_full_row(
            await acct.fetch_only_row(),
            _expected_row(
                purpose="generation_task",
                call_type="audio",
                model="qwen3-tts-flash",
                provider="dashscope",
                prompt="t",
                segment_id="E1S01",
                inputs={"voice": "Cherry", "parameters": {"language_type": "Chinese"}},
                status="failed",
                error_message="tts down",
            ),
        )


def _veo_backend(**result_fields: Any) -> _FakeVideoBackend:
    """Veo 3.1 on AI Studio: reports metering via GeminiVideoBackend's usage contract; the price list charges output seconds x resolution x audio."""
    return _FakeVideoBackend(
        provider="gemini-aistudio",
        model="veo-3.1-generate-preview",
        result_fields=result_fields,
        metered=lambda request, result: GeminiVideoBackend.metered_usage("veo-3.1-generate-preview", request, result),
    )


async def _generate_video(gen: MediaGenerator) -> None:
    await gen.generate_video_async(
        prompt="p",
        resource_type="videos",
        resource_id="E1S01",
        duration_seconds="8",
        resolution="720p",
    )


def _expected_video_row(**overrides: Any) -> dict[str, Any]:
    defaults: dict[str, Any] = {
        "purpose": "generation_task",
        "call_type": "video",
        "model": "veo-3.1-generate-preview",
        "prompt": "p",
        "resolution": "720p",
        "duration_seconds": 8,
        "aspect_ratio": "9:16",
        "generate_audio": True,
        "segment_id": "E1S01",
        "output_path": "videos/scene_E1S01.mp4",
    }
    defaults.update(overrides)
    return _expected_row(**defaults)


class TestVideoChannel:
    async def test_success_per_second_matrix_billing_full_row(self, tmp_path: Path, acct: _AccountingDb) -> None:
        gen = _media_generator(tmp_path, acct, video_backend=_veo_backend(usage_tokens=0))

        await _generate_video(gen)

        _assert_full_row(
            await acct.fetch_only_row(),
            _expected_video_row(provider="gemini-aistudio", cost_amount=pytest.approx(3.2), usage_tokens=0),
        )

    async def test_aistudio_bills_audio_even_when_result_reports_silence(
        self, tmp_path: Path, acct: _AccountingDb
    ) -> None:
        gen = _media_generator(tmp_path, acct, video_backend=_veo_backend(usage_tokens=0, generate_audio=False))

        await _generate_video(gen)

        # Provider reports no audio, overriding the requested audio: row records False, billed at (720p, no audio) 0.20 USD/s.
        _assert_full_row(
            await acct.fetch_only_row(),
            _expected_video_row(
                provider="gemini-aistudio", generate_audio=True, cost_amount=pytest.approx(3.2), usage_tokens=0
            ),
        )

    async def test_billed_duration_overrides_requested_duration(self, tmp_path: Path, acct: _AccountingDb) -> None:
        gen = _media_generator(tmp_path, acct, video_backend=_veo_backend(usage_tokens=0, duration_seconds=6))

        await _generate_video(gen)

        _assert_full_row(
            await acct.fetch_only_row(),
            _expected_video_row(
                provider="gemini-aistudio", duration_seconds=6, cost_amount=pytest.approx(2.4), usage_tokens=0
            ),
        )

    async def test_billed_duration_over_limit_falls_back_to_request(self, tmp_path: Path, acct: _AccountingDb) -> None:
        gen = _media_generator(tmp_path, acct, video_backend=_veo_backend(usage_tokens=0, duration_seconds=86_401))

        await _generate_video(gen)

        _assert_full_row(
            await acct.fetch_only_row(),
            _expected_video_row(
                provider="gemini-aistudio", duration_seconds=8, cost_amount=pytest.approx(3.2), usage_tokens=0
            ),
        )

    async def test_ark_per_token_billing(self, tmp_path: Path, acct: _AccountingDb) -> None:
        gen = _media_generator(
            tmp_path,
            acct,
            video_backend=_FakeVideoBackend(
                provider="ark",
                model="doubao-seedance-2-0-260128",
                result_fields={"usage_tokens": 1_000_000},
                metered=lambda request, result: Usage(
                    quantities={"video_tokens": result.usage_tokens if result is not None else 0},
                    dimensions={"resolution": request.resolution, "input_video": False},
                ),
            ),
        )

        await _generate_video(gen)

        _assert_full_row(
            await acct.fetch_only_row(),
            _expected_video_row(
                model="doubao-seedance-2-0-260128",
                provider="ark",
                cost_amount=pytest.approx(46.0),
                currency="CNY",
                usage_tokens=1_000_000,
            ),
        )

    async def test_failure_flips_failed_with_truncated_error(self, tmp_path: Path, acct: _AccountingDb) -> None:
        gen = _media_generator(
            tmp_path,
            acct,
            video_backend=_FakeVideoBackend(
                provider="gemini",
                model="veo-3.1-generate-preview",
                error=RuntimeError("v" * 600),
            ),
        )

        with pytest.raises(RuntimeError):
            await _generate_video(gen)

        _assert_full_row(
            await acct.fetch_only_row(),
            _expected_video_row(
                status="failed",
                error_message="v" * 500,
                output_path=None,
            ),
        )

    async def test_cancellation_settles_cancelled_and_reraises(self, tmp_path: Path, acct: _AccountingDb) -> None:
        gen = _media_generator(
            tmp_path,
            acct,
            video_backend=_FakeVideoBackend(
                provider="gemini",
                model="veo-3.1-generate-preview",
                error=asyncio.CancelledError(),
            ),
        )

        with pytest.raises(asyncio.CancelledError):
            await _generate_video(gen)

        _assert_full_row(
            await acct.fetch_only_row(),
            _expected_video_row(status="cancelled", output_path=None),
        )


def _clip_entry() -> CatalogEntry:
    """Test video entry: output seconds tiered by resolution x audio, input video billed per second, 2 reference images free per request."""
    return CatalogEntry(
        maker="acme",
        name="clip",
        media_type="video",
        display_name="clip",
        facts=VideoFacts(durations=(8,), resolutions=("720p", "1080p")),
        price=PriceTable(
            currency="USD",
            meters=(
                _meter(
                    "output_seconds",
                    ({"resolution": "720p", "audio": True}, 0.4),
                    ({"resolution": "720p", "audio": False}, 0.2),
                    ({"resolution": "1080p", "audio": True}, 0.6),
                    ({"resolution": "1080p", "audio": False}, 0.3),
                    dims=("resolution", "audio"),
                ),
                _meter("input_video_seconds", ({}, 0.1)),
                replace(_meter("input_images", ({}, 0.05)), free_allowance=2),
            ),
        ),
    )


def _clip_usage(request: VideoGenerationRequest, result: VideoGenerationResult | None) -> Usage:
    """Simulates the built-in call channel's report: output seconds and audio flag from the result, with 4s of input video and
    5 reference images; the call count is not in the price list.
    """
    assert result is not None
    return Usage(
        quantities={
            "output_seconds": result.duration_seconds or request.duration_seconds,
            "input_video_seconds": 4,
            "input_images": 5,
            "requests": 1,
        },
        dimensions={"resolution": request.resolution, "audio": result.generate_audio, "input_video": True},
    )


class TestCatalogPricedVideo:
    """Video settles against the model catalog's price list: metered items and selection dimensions reported by the call
    channel, free allowance and count-type metered items.
    """

    @pytest.mark.parametrize(
        ("resolution", "audio", "per_second"),
        [("720p", True, 0.4), ("720p", False, 0.2), ("1080p", True, 0.6), ("1080p", False, 0.3)],
    )
    async def test_resolution_audio_matrix_with_input_video_and_extra_reference_images(
        self,
        tmp_path: Path,
        acct: _AccountingDb,
        monkeypatch: pytest.MonkeyPatch,
        resolution: str,
        audio: bool,
        per_second: float,
    ) -> None:
        install_catalog(monkeypatch, catalog_of((_clip_entry(),), {"openai": ("acme/clip",)}))
        backend = _FakeVideoBackend(
            provider="openai",
            model="clip",
            result_fields={"generate_audio": audio},
            metered=_clip_usage,
        )
        gen = _media_generator(tmp_path, acct, video_backend=backend)

        await gen.generate_video_async(
            prompt="p", resource_type="videos", resource_id="E1S01", duration_seconds="8", resolution=resolution
        )

        # 8s x tier unit price + 4s input video x 0.1 + 3 reference images beyond the 2 free x 0.05; the call count is not in the price list, not billed.
        _assert_full_row(
            await acct.fetch_only_row(),
            _expected_video_row(
                model="clip",
                provider="openai",
                resolution=resolution,
                generate_audio=audio,
                cost_amount=pytest.approx(8 * per_second + 4 * 0.1 + 3 * 0.05),
            ),
        )

    async def test_channel_without_metered_usage_is_unpriced(
        self, tmp_path: Path, acct: _AccountingDb, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        install_catalog(monkeypatch, catalog_of((_clip_entry(),), {"openai": ("acme/clip",)}))
        gen = _media_generator(tmp_path, acct, video_backend=_FakeVideoBackend(provider="openai", model="clip"))

        await _generate_video(gen)

        # The built-in call channel reported no metering: none of the price list's metered items are hit, recorded as unpriced, no guessing from seconds.
        _assert_full_row(
            await acct.fetch_only_row(),
            _expected_video_row(model="clip", provider="openai", cost_amount=None, unpriced_reason="missing_rate"),
        )


class TestTextChannel:
    async def test_success_per_token_billing_full_row(self, acct: _AccountingDb) -> None:
        gen = TextGenerator(
            _FakeTextBackend(
                provider="gemini",
                model="gemini-3-flash-preview",
                input_tokens=1_000_000,
                output_tokens=1_000_000,
            ),
            Ledger(session_factory=acct.factory),
            "gemini-aistudio",
            purpose=CallPurpose.SCRIPT_GENERATION,
        )

        await gen.generate(TextGenerationRequest(prompt="文" * 700), project_name="demo")

        # 0.50 + 3.00 USD per million tokens; the accounting provider is the resolver id (gemini-aistudio), not backend.name (gemini).
        _assert_full_row(
            await acct.fetch_only_row(),
            _expected_row(
                purpose="script_generation",
                call_type="text",
                model="gemini-3-flash-preview",
                prompt="文" * 700,
                cost_amount=pytest.approx(3.5),
                provider="gemini-aistudio",
                input_tokens=1_000_000,
                output_tokens=1_000_000,
            ),
        )

    async def test_no_tokens_and_no_project_is_unpriced(self, acct: _AccountingDb) -> None:
        gen = TextGenerator(
            _FakeTextBackend(provider="gemini", model="gemini-3-flash-preview"),
            Ledger(session_factory=acct.factory),
            "gemini-aistudio",
            purpose=CallPurpose.SCRIPT_GENERATION,
        )

        await gen.generate(TextGenerationRequest(prompt="p"))

        # None of the price list's metered items got usage: the cost is unknown, recorded as unpriced rather than silently 0; project_name defaults to empty string.
        _assert_full_row(
            await acct.fetch_only_row(),
            _expected_row(
                purpose="script_generation",
                call_type="text",
                model="gemini-3-flash-preview",
                project_name="",
                prompt="p",
                provider="gemini-aistudio",
                cost_amount=None,
                unpriced_reason="missing_rate",
            ),
        )

    async def test_failure_flips_failed_with_truncated_error(self, acct: _AccountingDb) -> None:
        gen = TextGenerator(
            _FakeTextBackend(provider="gemini", model="gemini-3-flash-preview", error=ValueError("t" * 600)),
            Ledger(session_factory=acct.factory),
            "gemini-aistudio",
            purpose=CallPurpose.SCRIPT_GENERATION,
        )

        with pytest.raises(ValueError, match="t" * 600):
            await gen.generate(TextGenerationRequest(prompt="p"), project_name="demo")

        _assert_full_row(
            await acct.fetch_only_row(),
            _expected_row(
                purpose="script_generation",
                call_type="text",
                model="gemini-3-flash-preview",
                prompt="p",
                status="failed",
                error_message="t" * 500,
                provider="gemini-aistudio",
            ),
        )

    async def _seed_custom_model(self, acct: _AccountingDb, model_id: str, *, multiplier: float = 1.0) -> str:
        async with acct.factory() as session:
            provider = CustomProvider(
                display_name="自定供应商",
                discovery_format="openai",
                base_url="http://localhost:9",
                api_key="k",
            )
            session.add(provider)
            await session.flush()
            session.add(
                CustomProviderModel(
                    provider_id=provider.id,
                    model_id=model_id,
                    display_name="My Model",
                    endpoint="openai-chat",
                    multiplier=multiplier,
                )
            )
            await session.commit()
            return f"custom-{provider.id}"

    async def _generate(self, acct: _AccountingDb, provider_key: str, model_id: str) -> None:
        gen = TextGenerator(
            _FakeTextBackend(provider=provider_key, model=model_id, input_tokens=200_000, output_tokens=100_000),
            Ledger(session_factory=acct.factory),
            provider_key,
            purpose=CallPurpose.SCRIPT_GENERATION,
        )
        await gen.generate(TextGenerationRequest(prompt="p"), project_name="demo")

    async def test_custom_provider_priced_from_the_matched_entry(self, acct: _AccountingDb) -> None:
        provider_key = await self._seed_custom_model(acct, "relay/GPT-5.4", multiplier=0.5)

        await self._generate(acct, provider_key, "relay/GPT-5.4")

        # Name matches gpt-5.4: (0.2M x 2.5 + 0.1M x 15) / 1M = 2.0 USD, then times the model multiplier 0.5.
        _assert_full_row(
            await acct.fetch_only_row(),
            _expected_row(
                purpose="script_generation",
                call_type="text",
                model="relay/GPT-5.4",
                provider=provider_key,
                prompt="p",
                cost_amount=pytest.approx(1.0),
                currency="USD",
                input_tokens=200_000,
                output_tokens=100_000,
            ),
        )

    async def test_custom_model_without_an_entry_is_unpriced(self, acct: _AccountingDb) -> None:
        provider_key = await self._seed_custom_model(acct, "my-private-llm")

        await self._generate(acct, provider_key, "my-private-llm")

        row = await acct.fetch_only_row()
        assert (row["cost_amount"], row["unpriced_reason"]) == (None, "no_entry")


class _PromptFallbackTextBackend(_FakeTextBackend):
    """Structured output degrades to prompt injection: replies in order from ``replies`` with (text, input tokens, output tokens);
    every request has been billed.
    """

    def __init__(self, *, provider: str, model: str, replies: list[tuple[str, int, int]]) -> None:
        super().__init__(provider=provider, model=model)
        self._replies = replies

    async def generate(self, request: TextGenerationRequest) -> TextGenerationResult:
        replies = iter(self._replies)

        async def generate_once(_request: TextGenerationRequest) -> TextGenerationResult:
            text, input_tokens, output_tokens = next(replies)
            return TextGenerationResult(
                text=text,
                provider=self._provider,
                model=self._model,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
            )

        return await prompt_json_fallback(request, generate_once, provider=self._provider, model=self._model)


def _text_entry(name: str, *meters: Meter) -> CatalogEntry:
    return CatalogEntry(
        maker="acme",
        name=name,
        media_type="text",
        display_name=name,
        facts=TextFacts(),
        price=PriceTable(currency="USD", meters=meters),
    )


def _meter(meter: str, *rows: tuple[dict[str, object], float], dims: tuple[str, ...] = ()) -> Meter:
    return Meter(meter=meter, dims=dims, rows=tuple(PriceRow(when=when, price=price) for when, price in rows))


def _text_generator(acct: _AccountingDb, provider_id: str, model: str, **usage: int) -> TextGenerator:
    return TextGenerator(
        _FakeTextBackend(provider=provider_id, model=model, **usage),
        Ledger(session_factory=acct.factory),
        provider_id,
        purpose=CallPurpose.SCRIPT_GENERATION,
    )


async def _set_provider_multiplier(acct: _AccountingDb, provider_id: str, value: float) -> None:
    async with acct.factory() as session:
        await set_provider_multiplier(session, provider_id, value)
        await session.commit()


class TestCatalogPricedText:
    """Text settles against the model catalog's price list: non-overlapping metered items, context tiers, unpriced, and two-level multipliers."""

    async def test_context_tier_and_cache_meters_priced_separately(
        self, acct: _AccountingDb, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        tiered = ("context_tier",)
        entry = _text_entry(
            "tiered",
            _meter("uncached_input_tokens", ({"context_tier": 0}, 2.0), ({"context_tier": 200_000}, 4.0), dims=tiered),
            _meter("cache_read_tokens", ({"context_tier": 0}, 0.2), ({"context_tier": 200_000}, 0.4), dims=tiered),
            _meter("cache_write_5m_tokens", ({"context_tier": 0}, 2.5), ({"context_tier": 200_000}, 5.0), dims=tiered),
            _meter("cache_write_1h_tokens", ({}, 4.0)),
            _meter("output_tokens", ({"context_tier": 0}, 10.0), ({"context_tier": 200_000}, 15.0), dims=tiered),
        )
        install_catalog(monkeypatch, catalog_of((entry,), {"openai": ("acme/tiered",)}))

        await _text_generator(
            acct,
            "openai",
            "tiered",
            input_tokens=300_000,
            output_tokens=20_000,
            cache_read_tokens=100_000,
            cache_write_5m_tokens=40_000,
            cache_write_1h_tokens=10_000,
        ).generate(TextGenerationRequest(prompt="p"), project_name="demo")

        # Total input 300k (incl. cache reads/writes) exceeds 200k, so the whole request falls in the second tier: uncached input 150k x 4
        # + cache read 100k x 0.4 + 5-minute cache write 40k x 5 + 1-hour cache write 10k x 4 (untiered) + output 20k x 15, per million tokens = 1.18
        _assert_full_row(
            await acct.fetch_only_row(),
            _expected_row(
                purpose="script_generation",
                call_type="text",
                model="tiered",
                prompt="p",
                provider="openai",
                cost_amount=pytest.approx(1.18),
                input_tokens=300_000,
                output_tokens=20_000,
                cache_read_tokens=100_000,
                cache_write_5m_tokens=40_000,
                cache_write_1h_tokens=10_000,
            ),
        )

    async def test_fallback_requests_each_fall_into_their_own_context_tier(
        self, acct: _AccountingDb, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        tiered = ("context_tier",)
        entry = _text_entry(
            "tiered",
            _meter("uncached_input_tokens", ({"context_tier": 0}, 1.0), ({"context_tier": 200_000}, 2.0), dims=tiered),
            _meter("output_tokens", ({"context_tier": 0}, 10.0), ({"context_tier": 200_000}, 20.0), dims=tiered),
        )
        install_catalog(monkeypatch, catalog_of((entry,), {"openai": ("acme/tiered",)}))
        backend = _PromptFallbackTextBackend(
            provider="openai",
            model="tiered",
            replies=[("不是 JSON", 150_000, 1_000), ('{"ok": true}', 150_000, 1_000)],
        )

        await TextGenerator(
            backend, Ledger(session_factory=acct.factory), "openai", purpose=CallPurpose.SCRIPT_GENERATION
        ).generate(TextGenerationRequest(prompt="p", response_schema={"type": "object"}), project_name="demo")

        # Two requests of 150k input each, 300k combined exceeds 200k, but each one alone is in the first tier:
        # 2 x (150k x 1 + 1000 x 10) / 1M = 0.32; tiering by the combined total would give 0.64.
        _assert_full_row(
            await acct.fetch_only_row(),
            _expected_row(
                purpose="script_generation",
                call_type="text",
                model="tiered",
                prompt="p",
                provider="openai",
                cost_amount=pytest.approx(0.32),
                input_tokens=300_000,
                output_tokens=2_000,
            ),
        )

    async def test_usage_on_meter_missing_from_price_table_is_unpriced(
        self, acct: _AccountingDb, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        entry = _text_entry(
            "no-cache-price", _meter("uncached_input_tokens", ({}, 1.0)), _meter("output_tokens", ({}, 5.0))
        )
        install_catalog(monkeypatch, catalog_of((entry,), {"openai": ("acme/no-cache-price",)}))

        await _text_generator(
            acct, "openai", "no-cache-price", input_tokens=10_000, output_tokens=1_000, cache_read_tokens=8_000
        ).generate(TextGenerationRequest(prompt="p"), project_name="demo")

        # The provider reported cache hits but the price list has no cache-read price: no unit price for that part, the whole call is unpriced, not billed as 0.
        _assert_full_row(
            await acct.fetch_only_row(),
            _expected_row(
                purpose="script_generation",
                call_type="text",
                model="no-cache-price",
                prompt="p",
                provider="openai",
                cost_amount=None,
                unpriced_reason="missing_rate",
                input_tokens=10_000,
                output_tokens=1_000,
                cache_read_tokens=8_000,
            ),
        )

    async def test_missing_rate_without_default_is_unpriced(
        self, acct: _AccountingDb, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        entry = _text_entry(
            "tiered-only",
            _meter("uncached_input_tokens", ({}, 1.0)),
            _meter("output_tokens", ({"service_tier": "flex"}, 5.0), dims=("service_tier",)),
        )
        install_catalog(monkeypatch, catalog_of((entry,), {"openai": ("acme/tiered-only",)}))

        await _text_generator(acct, "openai", "tiered-only", input_tokens=1_000, output_tokens=1_000).generate(
            TextGenerationRequest(prompt="p"), project_name="demo"
        )

        # The request sent no service tier and the metered item has no default: no fallback to the flex tier; recorded as unpriced with a reason.
        _assert_full_row(
            await acct.fetch_only_row(),
            _expected_row(
                purpose="script_generation",
                call_type="text",
                model="tiered-only",
                prompt="p",
                provider="openai",
                cost_amount=None,
                unpriced_reason="missing_rate",
                input_tokens=1_000,
                output_tokens=1_000,
            ),
        )

    async def test_provider_and_model_multipliers_multiply(
        self, acct: _AccountingDb, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        entry = _text_entry("flat", _meter("uncached_input_tokens", ({}, 2.0)), _meter("output_tokens", ({}, 8.0)))
        data = catalog_of((entry,), {"openai": ("acme/flat",)})
        listing = data.builtin_providers["openai"]
        discounted = replace(listing, models=(replace(listing.models[0], multiplier=0.8),))
        install_catalog(monkeypatch, replace(data, builtin_providers={"openai": discounted}))
        await _set_provider_multiplier(acct, "openai", 0.5)

        await _text_generator(acct, "openai", "flat", input_tokens=1_000_000, output_tokens=1_000_000).generate(
            TextGenerationRequest(prompt="p"), project_name="demo"
        )

        _assert_full_row(
            await acct.fetch_only_row(),
            _expected_row(
                purpose="script_generation",
                call_type="text",
                model="flat",
                prompt="p",
                provider="openai",
                cost_amount=pytest.approx(4.0),
                input_tokens=1_000_000,
                output_tokens=1_000_000,
            ),
        )

    async def test_zero_multiplier_records_zero_without_pricing(
        self, acct: _AccountingDb, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The entry has no price list: with a non-zero multiplier it would be unpriced; ark-agent-plan's provider multiplier defaults to 0, so it records 0.
        entry = replace(_text_entry("subscription"), price=None)
        install_catalog(monkeypatch, catalog_of((entry,), {"ark-agent-plan": ("acme/subscription",)}))

        await _text_generator(acct, "ark-agent-plan", "subscription", input_tokens=1_000, output_tokens=1_000).generate(
            TextGenerationRequest(prompt="p"), project_name="demo"
        )

        _assert_full_row(
            await acct.fetch_only_row(),
            _expected_row(
                purpose="script_generation",
                call_type="text",
                model="subscription",
                prompt="p",
                provider="ark-agent-plan",
                cost_amount=0.0,
                input_tokens=1_000,
                output_tokens=1_000,
            ),
        )


class TestIdentityInvariant:
    async def test_media_records_resolver_provider_id_not_backend_name(
        self, tmp_path: Path, acct: _AccountingDb
    ) -> None:
        # backend.name reports a bare "gemini" while the resolver id is "gemini-aistudio": accounting must record the resolver id.
        gen = _media_generator(
            tmp_path,
            acct,
            image_backend=_FakeImageBackend(provider="gemini", model="gemini-3-pro-image"),
            image_provider_id="gemini-aistudio",
        )

        await gen.generate_image_async(prompt="p", resource_type="characters", resource_id="婉儿", image_size="2K")

        row = await acct.fetch_only_row()
        assert row["provider"] == "gemini-aistudio"

    def test_media_backend_without_provider_id_raises(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match=r"image backend and provider_id must be provided together"):
            MediaGenerator(
                tmp_path / "projects" / "demo",
                image_backend=_FakeImageBackend(provider="gemini", model="m"),
                image_provider_id=None,
            )

    def test_media_provider_id_without_backend_raises(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match=r"video backend and provider_id must be provided together"):
            MediaGenerator(
                tmp_path / "projects" / "demo",
                video_provider_id="gemini-aistudio",
            )

    def test_text_missing_provider_id_raises(self, acct: _AccountingDb) -> None:
        with pytest.raises(ValueError, match=r"text backend and provider_id must be provided together"):
            TextGenerator(
                _FakeTextBackend(provider="gemini", model="m"),
                Ledger(session_factory=acct.factory),
                cast(str, None),
                purpose=CallPurpose.SCRIPT_GENERATION,
            )


_RESUME_TASK_ID = "T-resume"


async def _pending_video_call(acct: _AccountingDb, *, task_id: str | None = _RESUME_TASK_ID) -> int:
    """Simulates a pending row already recorded on the submit side (the anchor for resume back-billing).

    Writes the pending row directly via UsageRepository -- in production the submit side enters through the start of the
    accounting bracket; here only the anchor row is needed, no bracket. ``task_id`` is the only key resume uses to find this row.
    """
    async with acct.factory() as session:
        return await UsageRepository(session).start_call(
            project_name="demo",
            call_type="video",
            model="veo-3.1-generate-preview",
            prompt="p",
            resolution="720p",
            duration_seconds=8,
            aspect_ratio="9:16",
            generate_audio=True,
            provider="gemini-aistudio",
            segment_id="E1S01",
            task_id=task_id,
            purpose=CallPurpose.GENERATION_TASK,
        )


async def _resume_video(gen: MediaGenerator, task_id: str | None = _RESUME_TASK_ID) -> None:
    await gen.resume_video_async(
        job_id="job-1",
        resource_type="videos",
        resource_id="E1S01",
        prompt="p",
        aspect_ratio="9:16",
        duration_seconds="8",
        resolution="720p",
        task_id=task_id,
    )


def _expected_resume_row(**overrides: Any) -> dict[str, Any]:
    # Resume back-billing does not write back output_path: finalize only flips status and cost-basis fields.
    defaults: dict[str, Any] = {
        "purpose": "generation_task",
        "provider": "gemini-aistudio",
        "task_id": _RESUME_TASK_ID,
        "call_type": "video",
        "model": "veo-3.1-generate-preview",
        "prompt": "p",
        "resolution": "720p",
        "duration_seconds": 8,
        "aspect_ratio": "9:16",
        "generate_audio": True,
        "segment_id": "E1S01",
        "output_path": None,
    }
    defaults.update(overrides)
    return _expected_row(**defaults)


class TestResumeChannel:
    async def test_success_finalizes_pending_with_auto_cost(self, tmp_path: Path, acct: _AccountingDb) -> None:
        await _pending_video_call(acct)
        gen = _media_generator(
            tmp_path,
            acct,
            video_backend=_veo_backend(usage_tokens=0, generate_audio=False, duration_seconds=6),
        )

        await _resume_video(gen)

        # Backend-reported values override the request basis: no audio + 6s -> (720p, no audio) 0.20 USD/s x 6s
        _assert_full_row(
            await acct.fetch_only_row(),
            _expected_resume_row(
                duration_seconds=6,
                generate_audio=True,
                cost_amount=pytest.approx(2.4),
                usage_tokens=0,
            ),
        )

    async def test_success_clamps_billed_duration_and_keeps_request_audio(
        self, tmp_path: Path, acct: _AccountingDb
    ) -> None:
        await _pending_video_call(acct)
        gen = _media_generator(
            tmp_path,
            acct,
            video_backend=_veo_backend(usage_tokens=0, generate_audio=None, duration_seconds=86_401),
        )

        await _resume_video(gen)

        # Over-limit billed duration falls back to the requested 8s; backend reported no audio flag (None), keeping the row's requested value True.
        _assert_full_row(
            await acct.fetch_only_row(),
            _expected_resume_row(cost_amount=pytest.approx(3.2), usage_tokens=0),
        )

    async def test_expired_flips_pending_to_failed_without_billing(self, tmp_path: Path, acct: _AccountingDb) -> None:
        await _pending_video_call(acct)
        gen = _media_generator(
            tmp_path,
            acct,
            video_backend=_FakeVideoBackend(
                provider="gemini",
                model="veo-3.1-generate-preview",
                resume_error=ResumeExpiredError(job_id="job-1", provider="gemini"),
            ),
        )

        with pytest.raises(ResumeExpiredError):
            await _resume_video(gen)

        # Expired back-billing flips to failed with zero cost; the original expiry exception text goes into the row; the classifier does not know this kind, so no code.
        _assert_full_row(
            await acct.fetch_only_row(),
            _expected_resume_row(
                status="failed",
                error_message="resume job job-1 expired or not found on provider gemini",
            ),
        )

    async def test_pending_guard_never_touches_terminal_row(self, tmp_path: Path, acct: _AccountingDb) -> None:
        call_id = await _pending_video_call(acct)
        # Pre-seed a terminal row already in success (simulating generate having finished) to verify the resume idempotency guard.
        async with acct.factory() as session:
            await UsageRepository(session).finish_call(
                call_id,
                status="success",
                settlement=SettlementInput(usage_tokens=0, generate_audio=True, billed_duration_seconds=8),
                output_path="/already/done.mp4",
            )
        terminal_snapshot = await acct.fetch_only_row()

        gen = _media_generator(tmp_path, acct, video_backend=_veo_backend(usage_tokens=0, duration_seconds=6))
        await _resume_video(gen)

        # WHERE status='pending' idempotency guard: the terminal row is untouched in full (incl. created_at/updated_at).
        assert await acct.fetch_only_row() == terminal_snapshot

    async def test_unlinked_call_row_leaves_row_pending(self, tmp_path: Path, acct: _AccountingDb) -> None:
        await _pending_video_call(acct, task_id=None)
        gen = _media_generator(tmp_path, acct, video_backend=_veo_backend(usage_tokens=0))

        await _resume_video(gen)

        # Legacy rows have no task_id to look up: no fuzzy-match back-billing, the row stays pending.
        _assert_full_row(
            await acct.fetch_only_row(),
            _expected_pending_row(
                purpose="generation_task",
                provider="gemini-aistudio",
                call_type="video",
                model="veo-3.1-generate-preview",
                prompt="p",
                resolution="720p",
                duration_seconds=8,
                aspect_ratio="9:16",
                generate_audio=True,
                segment_id="E1S01",
            ),
        )
