from typing import cast
from unittest.mock import patch

import pytest

from lib.backends.text_backends.base import TextTaskType
from lib.catalog import query as catalog
from lib.catalog.errors import ModelNotInCatalogError
from lib.config.recommended_models import FROZEN_SETTING_KEY
from lib.config.resolver import (
    ConfigResolver,
    VideoBucketCapabilityError,
    VideoGenerationType,
    _LayeredBackendKeys,
    _parse_int,
    caps_generation_mode,
    video_bucket_for_generation_mode,
)
from lib.config.service import (
    DEFAULT_REFERENCE_SINGLE_MAX_BYTES,
    DEFAULT_REFERENCE_TOTAL_MAX_BYTES,
    ConfigService,
    ProviderStatus,
)
from lib.generation.video_request_facts import project_video_capabilities_with_facts
from lib.video_runtime.auto_backends import auto_resolved_backends
from lib.video_runtime.image_resolution import ImageRuntime
from lib.video_runtime.resolution import VideoRuntime
from lib.video_runtime.text import TextRuntime
from tests.catalog_support import install_catalog, with_entry_changes


class _FakeConfigService:
    """Minimal ConfigService fake that only implements the methods the resolver needs."""

    def __init__(
        self,
        settings: dict[str, str] | None = None,
        *,
        ready_providers: list[ProviderStatus] | None = None,
    ):
        self._settings = settings or {}
        self._ready_providers = ready_providers

    async def get_setting(self, key: str, default: str = "") -> str:
        return self._settings.get(key, default)

    async def get_all_settings(self) -> dict[str, str]:
        return dict(self._settings)

    async def get_provider_config(self, provider: str) -> dict[str, str]:
        return {"api_key": f"key-{provider}"}

    async def get_all_provider_configs(self) -> dict[str, dict[str, str]]:
        return {"gemini-aistudio": {"api_key": "key-aistudio"}}


async def _video_caps(db_factory, project: dict, *, generation_type: VideoGenerationType | None = None) -> dict:
    """通过 VideoRuntime 读侧快照 + project_video_capabilities_with_facts 解析项目视频能力。"""
    bucket = generation_type or video_bucket_for_generation_mode(caps_generation_mode(project))
    read = await VideoRuntime(ConfigResolver(db_factory)).read_bucket(project, bucket)
    caps, _ = project_video_capabilities_with_facts(
        read.snapshot,
        project,
        generation_type=bucket,
        requested_audio=read.requested_audio,
    )
    return caps


class TestVideoGenerateAudio:
    """Verify video_generate_audio's default, global config, and project-level override priority."""

    async def test_default_is_true_when_db_empty(self):
        """Should return True when the DB has no value (consistent with Seedance/Grok defaulting to on)."""
        resolver = ConfigResolver.__new__(ConfigResolver)
        fake_svc = _FakeConfigService(settings={})
        result = await resolver._resolve_video_generate_audio_from_project(fake_svc, project=None)
        assert result is True

    async def test_global_true(self):
        """Returns True when the DB value is "true"."""
        resolver = ConfigResolver.__new__(ConfigResolver)
        fake_svc = _FakeConfigService(settings={"video_generate_audio": "true"})
        result = await resolver._resolve_video_generate_audio_from_project(fake_svc, project=None)
        assert result is True

    async def test_global_false(self):
        """Returns False when the DB value is "false"."""
        resolver = ConfigResolver.__new__(ConfigResolver)
        fake_svc = _FakeConfigService(settings={"video_generate_audio": "false"})
        result = await resolver._resolve_video_generate_audio_from_project(fake_svc, project=None)
        assert result is False

    async def test_bool_parsing_variants(self):
        """Verify parsing of various boolean strings."""
        resolver = ConfigResolver.__new__(ConfigResolver)
        for val, expected in [("TRUE", True), ("1", True), ("yes", True), ("0", False), ("no", False), ("", True)]:
            fake_svc = _FakeConfigService(settings={"video_generate_audio": val} if val else {})
            result = await resolver._resolve_video_generate_audio_from_project(fake_svc, project=None)
            assert result is expected, f"Failed for {val!r}: got {result}"

    async def test_project_override_true_over_global_false(self):
        """A project-level override of True takes priority over a global False."""
        resolver = ConfigResolver.__new__(ConfigResolver)
        fake_svc = _FakeConfigService(settings={"video_generate_audio": "false"})
        result = await resolver._resolve_video_generate_audio_from_project(
            fake_svc, project={"video_generate_audio": True}
        )
        assert result is True

    async def test_project_override_false_over_global_true(self):
        """A project-level override of False takes priority over a global True."""
        resolver = ConfigResolver.__new__(ConfigResolver)
        fake_svc = _FakeConfigService(settings={"video_generate_audio": "true"})
        result = await resolver._resolve_video_generate_audio_from_project(
            fake_svc, project={"video_generate_audio": False}
        )
        assert result is False

    async def test_project_override_string_value(self):
        """A project-level override given as a string is also parsed correctly."""
        resolver = ConfigResolver.__new__(ConfigResolver)
        fake_svc = _FakeConfigService(settings={"video_generate_audio": "true"})
        result = await resolver._resolve_video_generate_audio_from_project(
            fake_svc, project={"video_generate_audio": "false"}
        )
        assert result is False


class TestProviderConfig:
    """Verify that the provider config methods delegate to ConfigService."""

    async def test_provider_config(self, db_factory):
        resolver = ConfigResolver.__new__(ConfigResolver)
        fake_svc = _FakeConfigService()
        async with db_factory() as session:
            result = await resolver._resolve_provider_config(fake_svc, session, "gemini-aistudio")
        assert result == {"api_key": "key-gemini-aistudio"}

    async def test_all_provider_configs(self, db_factory):
        resolver = ConfigResolver.__new__(ConfigResolver)
        fake_svc = _FakeConfigService()
        async with db_factory() as session:
            result = await resolver._resolve_all_provider_configs(fake_svc, session)
        assert "gemini-aistudio" in result


class TestSessionReuse:
    """Verify session reuse of the session() context manager."""

    async def test_session_context_manager_reuses_single_session(self, db_factory):
        """Several calls under resolver.session() create only 1 session."""
        call_count = 0
        real_call = db_factory.__call__

        def counting_factory():
            nonlocal call_count
            call_count += 1
            return real_call()

        resolver = ConfigResolver(db_factory)

        # Without session(): each call creates a new session
        call_count = 0
        with patch.object(resolver, "_session_factory", side_effect=counting_factory):
            await resolver.video_generate_audio()
            await resolver.narration_defaults()
        assert call_count == 2, f"不使用 session() 应创建 2 个 session，实际 {call_count}"

        # With session(): only 1 session is created
        call_count = 0
        with patch.object(resolver, "_session_factory", side_effect=counting_factory):
            async with resolver.session() as r:
                await r.video_generate_audio()
                await r.narration_defaults()
                await r.provider_config("gemini-aistudio")
        # session() itself creates 1; inner calls reuse the bound session and create no more
        assert call_count == 1, f"使用 session() 应只创建 1 个 session，实际 {call_count}"

    async def test_bound_resolver_shares_session_object(self, db_factory):
        """A bound resolver's _open_session returns the same session object."""
        resolver = ConfigResolver(db_factory)
        sessions_seen = []

        async with resolver.session() as r:
            async with r._open_session() as (s1, _):
                sessions_seen.append(s1)
            async with r._open_session() as (s2, _):
                sessions_seen.append(s2)

        assert sessions_seen[0] is sessions_seen[1]

    async def test_unbound_resolver_creates_separate_sessions(self, db_factory):
        """An unbound resolver creates a different session on each _open_session."""
        resolver = ConfigResolver(db_factory)
        sessions_seen = []

        async with resolver._open_session() as (s1, _):
            sessions_seen.append(s1)
        async with resolver._open_session() as (s2, _):
            sessions_seen.append(s2)

        assert sessions_seen[0] is not sessions_seen[1]


def test_generation_mode_helpers():
    assert video_bucket_for_generation_mode("storyboard") == "i2v"
    assert video_bucket_for_generation_mode("reference_video") == "r2v"
    # Missing and unknown values (including the retired three-value grid) and non-string dirty data all land in the
    # default bucket
    assert video_bucket_for_generation_mode(None) == "i2v"
    assert video_bucket_for_generation_mode("bogus") == "i2v"
    assert video_bucket_for_generation_mode("grid") == "i2v"
    assert video_bucket_for_generation_mode(cast(str, ["reference_video"])) == "i2v"

    assert caps_generation_mode({"generation_mode": "reference_video"}) == "reference_video"
    assert caps_generation_mode({"generation_mode": "storyboard"}) == "storyboard"
    assert caps_generation_mode(None) is None
    assert caps_generation_mode({}) is None
    assert caps_generation_mode({"generation_mode": ""}) is None
    assert caps_generation_mode({"generation_mode": {"nested": "dict"}}) is None


@pytest.fixture
def active_aistudio_veo(monkeypatch):
    """AI Studio Veo 的计价与音轨口径仍由 gemini-video 端点实现；出厂目录已将其下线，这里在目录副本中设为可用。"""
    install_catalog(
        monkeypatch,
        with_entry_changes(
            catalog.factory_snapshot(),
            "gemini-aistudio",
            "veo-3.1-generate-preview",
            discontinued=False,
            shutdown_date=None,
        ),
    )


class TestVoiceConsistency:
    """Three-way derivation of voice_consistency (model capability x generation_mode x how character voices are bound).
    All of them use a real in-memory DB via `db_factory`, so per the tier rules in docs/standards/testing.md they belong
    in integration.
    """

    async def test_seedance_2_reference_video_is_native(self, db_factory):
        """reference_audio_mode=direct, generation_mode=reference_video and the project chose reference audio binding -> native."""
        caps = await _video_caps(
            db_factory,
            {
                "video_backend": "ark/doubao-seedance-2-0-260128",
                "generation_mode": "reference_video",
                "character_voice_binding": "reference_audio",
            },
        )
        assert caps["voice_consistency"] == "native"

    async def test_prompt_binding_downgrades_native_to_soft(self, db_factory):
        """When the project chooses the prompt soft constraint, a model with a native audio reference channel is also
        downgraded to soft: the voice is constrained only by voice_style.
        """
        caps = await _video_caps(
            db_factory,
            {
                "video_backend": "ark/doubao-seedance-2-0-260128",
                "generation_mode": "reference_video",
                "character_voice_binding": "prompt",
            },
        )
        assert caps["voice_consistency"] == "soft"

    async def test_missing_binding_defaults_to_prompt_and_downgrades(self, db_factory):
        """A missing field means the default tier (prompt soft constraint): a new project that does not write the field must
        not resolve to native.
        """
        caps = await _video_caps(
            db_factory,
            {
                "video_backend": "ark/doubao-seedance-2-0-260128",
                "generation_mode": "reference_video",
            },
        )
        assert caps["voice_consistency"] == "soft"

    async def test_unreadable_binding_falls_back_to_prompt(self, db_factory):
        """When project.json is hand-edited to an illegal value, it is read as the default tier and must not be upgraded to
        passing reference audio directly.
        """
        caps = await _video_caps(
            db_factory,
            {
                "video_backend": "ark/doubao-seedance-2-0-260128",
                "generation_mode": "reference_video",
                "character_voice_binding": ["reference_audio"],
            },
        )
        assert caps["voice_consistency"] == "soft"

    async def test_requested_generate_audio_is_exposed_separately_from_pricing_value(
        self, db_factory, active_aistudio_veo
    ):
        """caps exposes the user's silent intent and the pricing basis side by side: AI Studio Veo is always billed with audio,
        but when the project turns audio off the orchestration layer must read False (otherwise a silent video would still
        upload reference audio).
        """
        caps = await _video_caps(
            db_factory,
            {
                "video_backend": "gemini-aistudio/veo-3.1-generate-preview",
                "generation_mode": "reference_video",
                "video_generate_audio": False,
            },
        )
        assert caps["requested_generate_audio"] is False
        assert caps["generate_audio"] is True

    async def test_requested_generate_audio_defaults_to_true(self, db_factory):
        caps = await _video_caps(db_factory, {"video_backend": "ark/doubao-seedance-2-0-260128"})
        assert caps["requested_generate_audio"] is True

    async def test_seedance_2_non_reference_mode_downgrades_to_soft(self, db_factory):
        """Same model on a non-reference-to-video path: native implies an audio track, so the downgrade always lands on soft,
        not none.
        """
        caps = await _video_caps(
            db_factory,
            {
                "video_backend": "ark/doubao-seedance-2-0-260128",
                "generation_mode": "storyboard",
            },
        )
        assert caps["voice_consistency"] == "soft"

    async def test_seedance_2_missing_generation_mode_downgrades_to_soft(self, db_factory):
        """A missing generation_mode (not reference_video) also downgrades to soft."""
        caps = await _video_caps(db_factory, {"video_backend": "ark/doubao-seedance-2-0-260128"})
        assert caps["voice_consistency"] == "soft"

    async def test_aistudio_veo_always_soft_regardless_of_generation_mode(self, db_factory, active_aistudio_veo):
        """AI Studio Veo has no reference audio channel; even on the reference-to-video path it can only be soft (always has
        audio, so never none).
        """
        caps = await _video_caps(
            db_factory,
            {
                "video_backend": "gemini-aistudio/veo-3.1-generate-preview",
                "generation_mode": "reference_video",
            },
        )
        assert caps["voice_consistency"] == "soft"

    async def test_grok_imagine_soft(self, db_factory):
        """Grok Imagine: audio track can be toggled, no reference audio channel -> soft."""
        caps = await _video_caps(db_factory, {"video_backend": "grok/grok-imagine-video"})
        assert caps["voice_consistency"] == "soft"

    async def test_kling_v3_audio_models_are_soft(self, db_factory):
        """Kling v3 series declares audio capability -> soft (inject Voice_Profiles)."""
        for model_id in ("kling-v3", "kling-v3-omni"):
            caps = await _video_caps(db_factory, {"video_backend": f"kling/{model_id}"})
            assert caps["voice_consistency"] == "soft"

    async def test_kling_turbo_true_silent_is_none(self, db_factory):
        """Kling v2-5-turbo has no audio switch -> none."""
        caps = await _video_caps(db_factory, {"video_backend": "kling/kling-v2-5-turbo"})
        assert caps["voice_consistency"] == "none"

    async def test_minimax_true_silent_is_none(self, db_factory):
        """MiniMax truly silent model -> none."""
        caps = await _video_caps(db_factory, {"video_backend": "minimax/MiniMax-Hailuo-2.3"})
        assert caps["voice_consistency"] == "none"

    async def test_discontinued_model_is_rejected_instead_of_read(self, db_factory):
        """项目选的是已下线的模型（Agnes v2.0）：能力读取同调用一样报下线，不再给出能力。"""
        with pytest.raises(ModelNotInCatalogError) as excinfo:
            await _video_caps(db_factory, {"video_backend": "agnes/agnes-video-v2.0"})
        assert excinfo.value.code == "model_discontinued"

    async def test_custom_provider_without_overrides_defaults_to_soft(self, db_factory):
        """Custom provider without a generate_audio catalog declaration: same basis as default_tier_generates_audio; without a
        signal assume audio, and do not judge it a truly silent model out of nothing.
        """
        from lib.db.models.custom_provider import CustomProvider, CustomProviderModel

        async with db_factory() as session:
            provider = CustomProvider(
                display_name="Custom Voice",
                discovery_format="openai",
                base_url="https://example.com",
                api_key="xxx",
            )
            session.add(provider)
            await session.flush()
            model = CustomProviderModel(
                provider_id=provider.id,
                model_id="sora-like",
                display_name="Sora-like",
                endpoint="openai-video",
            )
            session.add(model)
            await session.commit()
            project_backend = f"custom-{provider.id}/sora-like"

        caps = await _video_caps(db_factory, {"video_backend": project_backend, "generation_mode": "reference_video"})
        # The openai-video endpoint does not carry reference_audio_capable, so an override cannot claim direct, hence not
        # native; without an audio-track catalog declaration assume audio -> soft, not none.
        assert caps["voice_consistency"] == "soft"

    async def test_custom_provider_with_direct_override_and_reference_video_is_native(self, db_factory):
        """Custom provider overriding reference_audio_mode=direct + limit > 0, reference-to-video path + reference audio
        binding -> native.
        """
        from lib.db.models.custom_provider import CustomProvider, CustomProviderModel

        async with db_factory() as session:
            provider = CustomProvider(
                display_name="Custom Seedance",
                discovery_format="openai",
                base_url="https://example.com",
                api_key="xxx",
            )
            session.add(provider)
            await session.flush()
            model = CustomProviderModel(
                provider_id=provider.id,
                model_id="seedance-like",
                display_name="Seedance-like",
                endpoint="ark-seedance-2",
                # The max_reference_images override is what puts this model into the r2v bucket: a reference-to-video project resolves
                # with the r2v bucket, and ark-seedance conservatively judges 0 for unlisted models, so without the override the
                # resolution gate would stop it before the capability query
                capability_overrides={
                    "reference_audio_mode": "direct",
                    "max_reference_audio_count": 2,
                    "max_reference_images": 4,
                },
            )
            session.add(model)
            await session.commit()
            project_backend = f"custom-{provider.id}/seedance-like"

        caps = await _video_caps(
            db_factory,
            {
                "video_backend": project_backend,
                "generation_mode": "reference_video",
                "character_voice_binding": "reference_audio",
            },
        )
        assert caps["voice_consistency"] == "native"


class TestLayeredBackendSkeleton:
    """「默认 + 任务类型桶」四级解析骨架：项目桶 > 项目默认 > 全局桶 > 全局默认 > None。"""

    @staticmethod
    def _keys(**overrides):
        params = {
            "media_type": "image",
            "project_bucket_key": "img_bucket",
            "project_default_key": "img_default",
            "global_bucket_key": "global_bucket",
            "global_default_key": "global_default",
        }
        params.update(overrides)
        return _LayeredBackendKeys(**params)

    @pytest.mark.parametrize("p_bucket", [False, True])
    @pytest.mark.parametrize("p_def", [False, True])
    @pytest.mark.parametrize("g_bucket", [False, True])
    @pytest.mark.parametrize("g_def", [False, True])
    async def test_four_level_priority_all_combinations(self, p_bucket, p_def, g_bucket, g_def):
        settings = {}
        if g_bucket:
            settings["global_bucket"] = "g-bucket/m"
        if g_def:
            settings["global_default"] = "g-def/m"
        project = {}
        if p_bucket:
            project["img_bucket"] = "p-bucket/m"
        if p_def:
            project["img_default"] = "p-def/m"

        resolver = ConfigResolver.__new__(ConfigResolver)
        fake_svc = _FakeConfigService(settings=settings)
        result = await resolver._configured_backend_pair(fake_svc, project, self._keys())

        if p_bucket:
            assert result == ("p-bucket", "m")
        elif p_def:
            assert result == ("p-def", "m")
        elif g_bucket:
            assert result == ("g-bucket", "m")
        elif g_def:
            assert result == ("g-def", "m")
        else:
            assert result is None

    async def test_none_keys_skip_that_level(self):
        """Layers whose key is None are skipped: when the project default layer is not declared, a same-named field in the
        project has no effect.
        """
        resolver = ConfigResolver.__new__(ConfigResolver)
        fake_svc = _FakeConfigService(settings={"global_default": "g-def/m"})
        project = {"img_default": "p-def/m"}
        keys = self._keys(project_bucket_key=None, project_default_key=None)
        result = await resolver._configured_backend_pair(fake_svc, project, keys)
        assert result == ("g-def", "m")

    async def test_empty_global_bucket_follows_default(self):
        """Global bucket key exists but has no valid value -> fall back to the global default layer (docs/adr/0054)."""
        resolver = ConfigResolver.__new__(ConfigResolver)
        fake_svc = _FakeConfigService(settings={"global_bucket": "", "global_default": "g-def/m"})
        result = await resolver._configured_backend_pair(fake_svc, None, self._keys())
        assert result == ("g-def", "m")

    async def test_project_bare_provider_is_rejected(self):
        """项目层的裸内置供应商报错，不按目录推荐补模型，也不回退全局默认（docs/adr/0099）。"""
        resolver = ConfigResolver.__new__(ConfigResolver)
        fake_svc = _FakeConfigService(settings={"global_default": "g-def/m"})
        with pytest.raises(ModelNotInCatalogError):
            await resolver._configured_backend_pair(fake_svc, {"img_bucket": "openai"}, self._keys())


def test_parse_int_variants():
    assert _parse_int("100", 7) == 100
    assert _parse_int("", 7) == 7
    assert _parse_int("abc", 7) == 7
    assert _parse_int("0", 7) == 7
    assert _parse_int("-5", 7) == 7  # "-5".isdigit() == False
    assert _parse_int(None, 7) == 7
    assert _parse_int(50, 7) == 50
    assert _parse_int(True, 7) == 7


class TestReferencePayloadLimits:
    """Verify reference_payload_limits defaults, per-provider overrides, error tolerance and the None short-circuit."""

    async def test_none_provider_returns_default_without_db(self):
        # No DB needed: provider_id=None returns the conservative generic default directly
        resolver = ConfigResolver.__new__(ConfigResolver)
        total, single = await resolver.reference_payload_limits(None)
        assert total == DEFAULT_REFERENCE_TOTAL_MAX_BYTES
        assert single == DEFAULT_REFERENCE_SINGLE_MAX_BYTES

    async def test_default_when_unset(self, db_factory):
        resolver = ConfigResolver(db_factory)
        total, single = await resolver.reference_payload_limits("gemini-aistudio")
        assert total == DEFAULT_REFERENCE_TOTAL_MAX_BYTES
        assert single == DEFAULT_REFERENCE_SINGLE_MAX_BYTES

    async def test_provider_override_applies(self, db_factory):
        async with db_factory() as session:
            svc = ConfigService(session)
            await svc.set_provider_config("gemini-aistudio", "reference_total_max_bytes", "1000000")
            await svc.set_provider_config("gemini-aistudio", "reference_single_max_bytes", "500000")
            await session.commit()
        resolver = ConfigResolver(db_factory)
        total, single = await resolver.reference_payload_limits("gemini-aistudio")
        assert (total, single) == (1000000, 500000)

    async def test_unknown_provider_falls_back_to_default(self, db_factory):
        resolver = ConfigResolver(db_factory)
        # Unknown provider -> get_provider_config raises ValueError -> caught, fall back to the default
        total, _single = await resolver.reference_payload_limits("totally-unknown-provider")
        assert total == DEFAULT_REFERENCE_TOTAL_MAX_BYTES

    async def test_non_numeric_override_falls_back(self, db_factory):
        async with db_factory() as session:
            svc = ConfigService(session)
            await svc.set_provider_config("gemini-aistudio", "reference_total_max_bytes", "not-a-number")
            await session.commit()
        resolver = ConfigResolver(db_factory)
        total, single = await resolver.reference_payload_limits("gemini-aistudio")
        assert total == DEFAULT_REFERENCE_TOTAL_MAX_BYTES
        assert single == DEFAULT_REFERENCE_SINGLE_MAX_BYTES


class TestPayloadPinnedVideoModel:
    """Execution identity pinned into the payload's task-type bucket key at enqueue: highest priority, and readable even by
    callers that do not commit to a bucket (resume).
    """

    async def test_pinned_bucket_key_wins_over_project(self, db_factory):
        project = {"video_provider_i2v": "vidu/viduq3-pro", "video_backend": "grok/grok-imagine-video"}
        payload = {"video_provider_i2v": "ark/doubao-seedance-2-0-260128"}
        read = await VideoRuntime(ConfigResolver(db_factory)).read_bucket(project, "i2v", payload=payload)
        assert (read.snapshot.provider_id, read.snapshot.model_id) == ("ark", "doubao-seedance-2-0-260128")

    async def test_pinned_bucket_key_skips_capability_gate(self, db_factory):
        """A pinned identity only passes identity availability, not the capability gate: an already-queued task runs per its
        payload as usual, without retroactive checks.

        What is pinned is the i2v-only viduq3-pro resolved as r2v; going through the capability gate would error.
        """
        payload = {"video_provider_r2v": "vidu/viduq3-pro"}
        read = await VideoRuntime(ConfigResolver(db_factory)).read_bucket(None, "r2v", payload=payload)
        assert (read.snapshot.provider_id, read.snapshot.model_id) == ("vidu", "viduq3-pro")

    async def test_pinned_bucket_key_hit_without_capability(self, db_factory):
        """Resume basis (generation_type=None): enqueue writes only one bucket key, which is hit when found in the fixed bucket
        order.
        """
        project = {"video_backend": "grok/grok-imagine-video"}
        payload = {"video_provider_r2v": "ark/doubao-seedance-2-0-260128"}
        read = await VideoRuntime(ConfigResolver(db_factory)).read_bucket(project, None, payload=payload)
        assert (read.snapshot.provider_id, read.snapshot.model_id) == ("ark", "doubao-seedance-2-0-260128")

    async def test_pin_of_other_bucket_ignored_when_capability_given(self, db_factory):
        """When generation_type is explicit, only that bucket's key counts; another bucket's pin does not take effect across
        buckets.
        """
        project = {"video_backend": "grok/grok-imagine-video"}
        payload = {"video_provider_r2v": "ark/doubao-seedance-2-0-260128"}
        read = await VideoRuntime(ConfigResolver(db_factory)).read_bucket(project, "i2v", payload=payload)
        assert (read.snapshot.provider_id, read.snapshot.model_id) == ("grok", "grok-imagine-video")

    async def test_pin_of_unavailable_provider_raises_instead_of_falling_back(self, db_factory):
        """The pinned provider has gone offline: error, do not fall back to the config layer.

        Falling back means running on a different provider, and resume would even poll the original provider's
        provider_job_id with another backend.
        """
        project = {"video_backend": "grok/grok-imagine-video"}
        payload = {"video_provider_i2v": "seedance/legacy"}
        with pytest.raises(ModelNotInCatalogError) as excinfo:
            await VideoRuntime(ConfigResolver(db_factory)).read_bucket(project, "i2v", payload=payload)
        assert excinfo.value.provider_id == "seedance"

    async def test_pin_of_deleted_builtin_model_raises(self, db_factory):
        """The pinned built-in model was deleted by a registry upgrade: error, do not continue with a dangling identity."""
        project = {"video_backend": "grok/grok-imagine-video"}
        payload = {"video_provider_i2v": "ark/retired-model"}
        with pytest.raises(ModelNotInCatalogError) as excinfo:
            await VideoRuntime(ConfigResolver(db_factory)).read_bucket(project, "i2v", payload=payload)
        assert excinfo.value.model_id == "retired-model"

    async def test_pin_of_non_video_builtin_model_raises(self, db_factory):
        """The pinned built-in model is not a video model: error too, do not silently use the config layer's video model."""
        project = {"video_backend": "grok/grok-imagine-video"}
        payload = {"video_provider_i2v": "ark/doubao-seedream-4-0-250828"}
        with pytest.raises(ModelNotInCatalogError):
            await VideoRuntime(ConfigResolver(db_factory)).read_bucket(project, "i2v", payload=payload)

    async def test_malformed_pin_falls_through_to_config(self, db_factory):
        """A bucket key in non-composite form (missing model) is treated as unpinned and falls back to the config layer."""
        project = {"video_backend": "grok/grok-imagine-video"}
        read = await VideoRuntime(ConfigResolver(db_factory)).read_bucket(
            project, None, payload={"video_provider_i2v": "ark"}
        )
        assert (read.snapshot.provider_id, read.snapshot.model_id) == ("grok", "grok-imagine-video")

    async def test_custom_provider_pin_survives_resume_resolution(self, db_factory):
        """Interrupted video task of a custom provider resumes: keep the model replayed from the checkpoint, without falling
        back to the project config and switching models.
        """
        from lib.db.models.custom_provider import CustomProvider, CustomProviderModel

        async with db_factory() as session:
            provider = CustomProvider(
                display_name="Custom Pinned",
                discovery_format="openai",
                base_url="https://example.com",
                api_key="xxx",
            )
            session.add(provider)
            await session.flush()
            session.add(
                CustomProviderModel(
                    provider_id=provider.id,
                    model_id="pinned-model",
                    display_name="Pinned",
                    endpoint="openai-video",
                    is_enabled=True,
                    is_default=True,
                )
            )
            await session.commit()
            provider_id = f"custom-{provider.id}"

        read = await VideoRuntime(ConfigResolver(db_factory)).read_bucket(
            {"video_backend": "grok/grok-imagine-video"},
            None,
            payload={"video_provider_i2v": f"{provider_id}/pinned-model"},
        )
        assert (read.snapshot.provider_id, read.snapshot.model_id) == (provider_id, "pinned-model")

    async def test_disabled_pinned_custom_model_raises_instead_of_switching(self, db_factory):
        """The custom model pinned by the checkpoint was disabled before resume: error, do not converge to the default model.

        Running with another model means silently switching models, and resume would even poll the original model's
        provider_job_id with another backend.
        """
        from lib.db.models.custom_provider import CustomProvider, CustomProviderModel

        async with db_factory() as session:
            provider = CustomProvider(
                display_name="Custom Pinned",
                discovery_format="openai",
                base_url="https://example.com",
                api_key="xxx",
            )
            session.add(provider)
            await session.flush()
            session.add_all(
                [
                    CustomProviderModel(
                        provider_id=provider.id,
                        model_id="pinned-model",
                        display_name="Pinned",
                        endpoint="openai-video",
                        is_enabled=False,
                        is_default=False,
                    ),
                    CustomProviderModel(
                        provider_id=provider.id,
                        model_id="other-model",
                        display_name="Other",
                        endpoint="openai-video",
                        is_enabled=True,
                        is_default=True,
                    ),
                ]
            )
            await session.commit()
            provider_id = f"custom-{provider.id}"

        with pytest.raises(VideoBucketCapabilityError) as excinfo:
            await VideoRuntime(ConfigResolver(db_factory)).read_bucket(
                {"video_backend": "grok/grok-imagine-video"},
                None,
                payload={"video_provider_i2v": f"{provider_id}/pinned-model"},
            )
        assert excinfo.value.model_id == "pinned-model"
        assert excinfo.value.generation_type == "i2v"


class TestAutoResolvedBackendsPreview:
    """全层留空时自动选中模型的只读预览，与统一运行时层解析同一口径。"""

    @staticmethod
    async def _execution_pairs(resolver: ConfigResolver) -> dict[str, tuple[str, str] | None]:
        """The model the execution path resolves for each purpose when all layers are empty; None when none can be chosen."""

        async def _or_none(coro):
            try:
                return await coro
            except ValueError:
                return None

        async def _image_pair(bucket):
            snap = await ImageRuntime(resolver).read_bucket(None, bucket)
            return (snap.provider_id, snap.model_id)

        async def _video_pair(bucket):
            read = await VideoRuntime(resolver).read_bucket(None, bucket)
            return (read.snapshot.provider_id, read.snapshot.model_id)

        async def _text_pair():
            target = await TextRuntime(resolver).for_task(TextTaskType.SCRIPT, None)
            return (target.snapshot.provider_id, target.snapshot.model_id)

        async def _audio_pair():
            from lib.video_runtime.audio import AudioRuntime

            identity = await AudioRuntime(resolver).read_identity(None)
            return identity.provider_id, identity.model_id

        return {
            "t2i": await _or_none(_image_pair("t2i")),
            "i2i": await _or_none(_image_pair("i2i")),
            "i2v": await _or_none(_video_pair("i2v")),
            "r2v": await _or_none(_video_pair("r2v")),
            "text": await _or_none(_text_pair()),
            "audio": await _or_none(_audio_pair()),
        }

    async def test_ready_builtin_providers_are_not_previewed(self, db_factory):
        """就绪的内置供应商不按目录推荐进入预览，与执行期一致（docs/adr/0099）。"""
        async with db_factory() as session:
            svc = ConfigService(session)
            await svc.set_setting(FROZEN_SETTING_KEY, "[]")
            await svc.set_provider_config("gemini-aistudio", "api_key", "k")
            await session.commit()
        resolver = ConfigResolver(db_factory)
        preview = await auto_resolved_backends(resolver)
        executed = await self._execution_pairs(resolver)
        assert preview == executed
        assert preview == {"t2i": None, "i2i": None, "i2v": None, "r2v": None, "text": None, "audio": None}

    async def test_custom_fallback_filters_by_bucket_and_reports_missing_media(self, db_factory):
        """With no ready built-in provider, take the custom default per bucket; when that media has no candidate at all it is
        None, without error.
        """
        from lib.custom_provider import make_provider_id
        from lib.db.models.custom_provider import CustomProvider, CustomProviderModel

        async with db_factory() as session:
            await ConfigService(session).set_setting(FROZEN_SETTING_KEY, "[]")
            provider = CustomProvider(
                display_name="Prov", discovery_format="openai", base_url="https://api.example.com", api_key="k"
            )
            session.add(provider)
            await session.flush()
            session.add_all(
                [
                    CustomProviderModel(
                        provider_id=provider.id,
                        model_id="t2i-m",
                        display_name="T2I",
                        endpoint="openai-images-generations",
                        is_default=True,
                        is_enabled=True,
                    ),
                    CustomProviderModel(
                        provider_id=provider.id,
                        model_id="i2i-m",
                        display_name="I2I",
                        endpoint="openai-images-edits",
                        is_default=True,
                        is_enabled=True,
                    ),
                ]
            )
            await session.commit()
            pid = make_provider_id(provider.id)

        resolver = ConfigResolver(db_factory)
        preview = await auto_resolved_backends(resolver)
        executed = await self._execution_pairs(resolver)
        assert preview == {
            "t2i": (pid, "t2i-m"),
            "i2i": (pid, "i2i-m"),
            "i2v": None,
            "r2v": None,
            "text": None,
            "audio": None,
        }
        assert preview == executed

