"""Capacity table: provider x media_type -> limit, three load paths (env / declared default / DB) and tri-state get.

Belongs to the generation worker like ``test_generation_worker_module``, but the object under test is
``CapacityTable`` itself; scheduling, leases and the orphan scan do not go through it, hence a separate file.
"""

import pytest

from lib.catalog import query as catalog
from lib.generation.generation_worker import CapacityTable
from tests.fakes import bind_safe_session_factory


class TestCapacityTable:
    """Capacity table: provider x media_type -> limit, tri-state get + reload only swaps the numbers."""

    def test_get_three_states(self):
        table = CapacityTable(
            _limits={"known": {"image": 4, "video": 0}},
            _defaults={"image": 5, "video": 3},
        )
        # Known + lane in table -> registered value (including 0 = lane not supported)
        assert table.get("known", "image") == 4
        assert table.get("known", "video") == 0
        # Known + lane not in table -> 0
        assert table.get("known", "audio") == 0
        # Completely unknown -> default, and a pure lookup does not write back
        assert table.get("unknown", "image") == 5
        assert table.get("unknown", "video") == 3
        assert "unknown" not in table._limits

    def test_replace_only_swaps_numbers(self):
        table = CapacityTable(_limits={"p": {"image": 3, "video": 3}}, _defaults={"image": 5, "video": 3})
        table.replace({"p": {"image": 9, "video": 1}})
        assert table.get("p", "image") == 9
        assert table.get("p", "video") == 1
        # Default not affected by replace
        assert table.get("unknown", "image") == 5

    def test_from_env_derives_support_and_defaults(self, monkeypatch):
        from lib.config.registry import PROVIDER_REGISTRY

        monkeypatch.delenv("IMAGE_MAX_WORKERS", raising=False)
        monkeypatch.delenv("VIDEO_MAX_WORKERS", raising=False)
        monkeypatch.delenv("AUDIO_MAX_WORKERS", raising=False)
        table = CapacityTable.from_env()
        for pid, meta in PROVIDER_REGISTRY.items():
            assert pid in table._limits
            for lane, global_default in (("image", 5), ("video", 3), ("audio", 10)):
                if lane not in catalog.provider_media_types(pid):
                    assert table.get(pid, lane) == 0
                elif lane not in meta.default_concurrency:
                    # Lanes with no declared factory default must fall to the hard-coded global default. This assertion does not read
                    # meta.default_concurrency, so it is not a tautology and catches drift in the load fallback. Lanes with a declared
                    # default (e.g. agnes video) have their literal values pinned by that provider's own tests; we do not derive from meta
                    # here, otherwise it would hold for any declared value and guard nothing.
                    assert table.get(pid, lane) == global_default

    def test_from_env_reads_env(self, monkeypatch):
        monkeypatch.setenv("IMAGE_MAX_WORKERS", "7")
        monkeypatch.setenv("VIDEO_MAX_WORKERS", "2")
        table = CapacityTable.from_env()
        # The lazy default for unknown providers follows env
        assert table.get("unknown", "image") == 7
        assert table.get("unknown", "video") == 2

    async def test_from_db_known_providers_and_unsupported_lanes_zero(self):
        """from_db: all registry providers are known, unsupported lanes are forced to 0.

        Only assert invariants independent of config values (known + unsupported -> 0), to avoid env coupling from config
        overrides in a local dev DB.
        """
        from lib.config.registry import PROVIDER_REGISTRY

        table = await CapacityTable.from_db()
        for pid in PROVIDER_REGISTRY:
            assert pid in table._limits
            if "image" not in catalog.provider_media_types(pid):
                assert table.get(pid, "image") == 0
            if "video" not in catalog.provider_media_types(pid):
                assert table.get(pid, "video") == 0

    @staticmethod
    def _stub_from_db_sources(
        monkeypatch,
        configs: dict[str, dict[str, str]],
        custom_providers=None,
        custom_endpoints=None,
    ) -> None:
        """Replace the three data sources of from_db (provider config / custom providers / custom endpoints) with in-memory data.

        custom_providers: return value of ``list_providers_with_models``, shaped like ``[(provider, models), ...]``;
        empty by default.
        custom_endpoints: ``auto-increment id -> custom_endpoint row``, used to resolve model rows attached to a ``ce-``
        endpoint; empty by default.
        """
        from unittest.mock import AsyncMock, MagicMock

        for env in ("IMAGE_MAX_WORKERS", "VIDEO_MAX_WORKERS", "AUDIO_MAX_WORKERS"):
            monkeypatch.delenv(env, raising=False)

        class _FakeSessionCtx:
            async def __aenter__(self):
                return MagicMock()

            async def __aexit__(self, *exc_info):
                return False

        bind_safe_session_factory(monkeypatch, lambda: _FakeSessionCtx())
        monkeypatch.setattr(
            "lib.config.service.ConfigService.get_all_provider_configs",
            AsyncMock(return_value=configs),
        )
        monkeypatch.setattr(
            "lib.db.repositories.custom_provider_repo.CustomProviderRepository.list_providers_with_models",
            AsyncMock(return_value=custom_providers or []),
        )
        endpoint_rows = custom_endpoints or {}

        async def _get_endpoint(_self, endpoint_id: int):
            return endpoint_rows.get(endpoint_id)

        monkeypatch.setattr("lib.db.repositories.custom_endpoint_repo.CustomEndpointRepository.get", _get_endpoint)

    @staticmethod
    def _fake_custom_provider(
        pid: str,
        *,
        image=None,
        video=None,
        audio=None,
        endpoints=("openai-images",),
        discovery_format="openai",
    ):
        """Build a ``(provider, models)`` tuple for list_providers_with_models to return."""
        from types import SimpleNamespace

        provider = SimpleNamespace(
            provider_id=pid,
            discovery_format=discovery_format,
            image_max_workers=image,
            video_max_workers=video,
            audio_max_workers=audio,
        )
        models = [SimpleNamespace(endpoint=ep, is_enabled=True) for ep in endpoints]
        return provider, models

    async def test_from_db_custom_provider_columns_used(self, monkeypatch):
        """Custom provider: column has a value -> take the column value (projected onto its supported lanes)."""
        self._stub_from_db_sources(
            monkeypatch,
            {},
            custom_providers=[
                self._fake_custom_provider(
                    "custom-1",
                    image=2,
                    video=7,
                    endpoints=("openai-images", "newapi-video"),
                )
            ],
        )

        table = await CapacityTable.from_db()

        assert table.get("custom-1", "image") == 2
        assert table.get("custom-1", "video") == 7
        # Unsupported lane (no audio model) is projected to 0
        assert table.get("custom-1", "audio") == 0

    async def test_from_db_custom_endpoint_model_takes_its_lane_from_the_definition(self, monkeypatch):
        """Model row attached to a ce- endpoint: the lane is decided by the media type of the resolved endpoint spec; the key
        prefix implies no media type.
        """
        from types import SimpleNamespace

        from tests.factories import custom_endpoint_definition

        self._stub_from_db_sources(
            monkeypatch,
            {},
            custom_providers=[
                self._fake_custom_provider(
                    "custom-2",
                    image=None,
                    video=4,
                    endpoints=("ce-7",),
                )
            ],
            custom_endpoints={7: SimpleNamespace(id=7, definition=custom_endpoint_definition())},
        )

        table = await CapacityTable.from_db()

        assert table.get("custom-2", "video") == 4
        assert table.get("custom-2", "image") == 0

    async def test_from_db_reads_the_endpoint_lane_through_the_real_repositories(self, monkeypatch, file_db_factory):
        """Run the lane projection of ce- endpoints through the real database and real repositories.

        The rest of this group swap the three data sources for in-memory values, which is fast but never touches real SQL or
        row shapes; this case writes real rows and uses real repositories, so it fails if a query or column name on the
        endpoint-resolution path drifts.
        """
        from lib.db.repositories.custom_endpoint_repo import CustomEndpointRepository
        from lib.db.repositories.custom_provider_repo import CustomProviderRepository
        from tests.factories import comfyui_endpoint_definition

        for env in ("IMAGE_MAX_WORKERS", "VIDEO_MAX_WORKERS", "AUDIO_MAX_WORKERS"):
            monkeypatch.delenv(env, raising=False)
        definition = comfyui_endpoint_definition(media_type="image")
        async with file_db_factory() as session:
            endpoint = await CustomEndpointRepository(session).create(
                definition=definition,
                kind="comfyui",
                schema_version=definition["schema_version"],
                media_type="image",
                display_name="我的画图 workflow",
            )
            await CustomProviderRepository(session).create_provider(
                display_name="我的 ComfyUI",
                discovery_format="comfyui",
                base_url="http://comfy.invalid:8188",
                api_key="",
                models=[
                    {
                        "model_id": "wan-i2i",
                        "display_name": "wan-i2i",
                        "endpoint": f"ce-{endpoint.id}",
                    }
                ],
                image_max_workers=6,
            )
            await session.commit()
        bind_safe_session_factory(monkeypatch, file_db_factory)

        table = await CapacityTable.from_db()

        # The endpoint definition says it is an image endpoint, so the lane lands on image; the key prefix implies no media
        # type.
        assert table.get("custom-1", "image") == 6
        assert table.get("custom-1", "video") == 0

    async def test_from_db_comfyui_provider_defaults_each_lane_to_one(self, monkeypatch):
        """comfyui protocol with NULL concurrency columns: image and video get 1 each, not the global defaults 5 / 3.

        A ComfyUI instance usually has a single GPU behind it; running more in parallel just queues on the remote side.
        """
        from types import SimpleNamespace

        from tests.factories import comfyui_endpoint_definition

        image_definition = comfyui_endpoint_definition(media_type="image")
        self._stub_from_db_sources(
            monkeypatch,
            {},
            custom_providers=[
                self._fake_custom_provider(
                    "custom-9",
                    endpoints=("ce-1", "ce-2"),
                    discovery_format="comfyui",
                )
            ],
            custom_endpoints={
                1: SimpleNamespace(id=1, definition=comfyui_endpoint_definition()),
                2: SimpleNamespace(id=2, definition=image_definition),
            },
        )

        table = await CapacityTable.from_db()

        assert table.get("custom-9", "video") == 1
        assert table.get("custom-9", "image") == 1

    async def test_from_db_comfyui_provider_keeps_an_explicit_column(self, monkeypatch):
        """A column value the user explicitly raised wins over the protocol default; the default is only the fallback when the
        column is NULL.
        """
        from types import SimpleNamespace

        from tests.factories import comfyui_endpoint_definition

        self._stub_from_db_sources(
            monkeypatch,
            {},
            custom_providers=[
                self._fake_custom_provider(
                    "custom-9",
                    video=3,
                    endpoints=("ce-1",),
                    discovery_format="comfyui",
                )
            ],
            custom_endpoints={1: SimpleNamespace(id=1, definition=comfyui_endpoint_definition())},
        )

        table = await CapacityTable.from_db()

        assert table.get("custom-9", "video") == 3

    async def test_from_db_other_protocols_keep_the_global_default(self, monkeypatch):
        """The protocol default belongs only to comfyui: other custom providers with NULL columns still use the global default."""
        self._stub_from_db_sources(
            monkeypatch,
            {},
            custom_providers=[self._fake_custom_provider("custom-4", endpoints=("newapi-video",))],
        )

        table = await CapacityTable.from_db()

        assert table.get("custom-4", "video") == 3

    async def test_from_db_skips_a_model_row_whose_endpoint_is_gone(self, monkeypatch):
        """Endpoint cannot be resolved: do not open a lane from that row; the capacity of the other providers refreshes as usual."""
        self._stub_from_db_sources(
            monkeypatch,
            {},
            custom_providers=[
                self._fake_custom_provider("custom-2", image=None, video=4, endpoints=("ce-7",)),
                self._fake_custom_provider("custom-3", image=None, video=5, endpoints=("newapi-video",)),
            ],
            custom_endpoints={},
        )

        table = await CapacityTable.from_db()

        assert table.get("custom-2", "video") == 0
        assert table.get("custom-3", "video") == 5

    async def test_from_db_custom_provider_null_falls_back_to_global_default(self, monkeypatch):
        """Custom provider: column is None -> fall back to the global default (two fallback levels, no declared-default level)."""
        self._stub_from_db_sources(
            monkeypatch,
            {},
            custom_providers=[
                self._fake_custom_provider(
                    "custom-9",
                    image=None,
                    video=None,
                    endpoints=("openai-images", "newapi-video"),
                )
            ],
        )

        table = await CapacityTable.from_db()

        # Global defaults image=5 / video=3 (env already cleared in _stub)
        assert table.get("custom-9", "image") == 5
        assert table.get("custom-9", "video") == 3

    @pytest.mark.parametrize("dirty", ["", "3.7", "abc"])
    async def test_from_db_dirty_value_falls_back_per_key(self, monkeypatch, caplog, dirty):
        """A dirty stored value for a single key only falls back that key's default with a warning; it does not break loading
        the whole table.
        """
        import logging

        self._stub_from_db_sources(
            monkeypatch,
            {
                "ark": {"image_max_workers": dirty, "video_max_workers": "2"},
                "gemini-aistudio": {"image_max_workers": "7"},
            },
        )

        with caplog.at_level(logging.WARNING, logger="lib.generation.generation_worker"):
            table = await CapacityTable.from_db()

        # The dirty key falls back to the env default (image=5) with a warning
        assert table.get("ark", "image") == 5
        assert "image_max_workers" in caplog.text
        # Other valid keys of the same provider and other providers' config take effect normally
        assert table.get("ark", "video") == 2
        assert table.get("gemini-aistudio", "image") == 7

    async def test_from_db_negative_value_clamps_to_zero(self, monkeypatch, caplog):
        """A parseable negative number keeps the clamp semantics (-> 0); it is not treated as a dirty value falling back to the
        default, but a warning is left for observability.
        """
        import logging

        self._stub_from_db_sources(monkeypatch, {"ark": {"video_max_workers": "-1"}})

        with caplog.at_level(logging.WARNING, logger="lib.generation.generation_worker"):
            table = await CapacityTable.from_db()

        assert table.get("ark", "video") == 0
        assert "video_max_workers" in caplog.text

    @staticmethod
    def _registry_with_declared_defaults(monkeypatch) -> None:
        """Inject a synthetic registry with per-lane default concurrency declarations, to avoid coupling to any real provider's
        values.

        - ``declared-video``: supports image+video, declares video default 1 (declared default < global default 3).
        - ``declared-audio``: supports audio, declares audio default 12 (declared default > global default 10), covering
          the upward fallback of the audio lane (declared default beats global default).
        - ``plain-video``: supports video, no declaration -> uses the global default.
        - ``declared-unsupported``: supports only video but declares an image default -> that lane is still projected to 0.
        """
        from arcreel_catalog_core import AudioFacts, CatalogEntry, ImageFacts, VideoFacts
        from lib.config.registry import ProviderMeta
        from tests.catalog_support import catalog_of, install_catalog

        def _meta(**kwargs) -> ProviderMeta:
            return ProviderMeta(display_name="t", required_keys=[], **kwargs)

        registry = {
            "declared-video": _meta(default_concurrency={"video": 1}),
            "declared-audio": _meta(default_concurrency={"audio": 12}),
            "plain-video": _meta(),
            "declared-unsupported": _meta(default_concurrency={"image": 2}),
        }
        entries = (
            CatalogEntry(maker="t", name="img", media_type="image", display_name="M", facts=ImageFacts()),
            CatalogEntry(maker="t", name="vid", media_type="video", display_name="M", facts=VideoFacts(durations=(5,))),
            CatalogEntry(maker="t", name="aud", media_type="audio", display_name="M", facts=AudioFacts()),
        )
        providers = {
            "declared-video": ("t/img", "t/vid"),
            "declared-audio": ("t/aud",),
            "plain-video": ("t/vid",),
            "declared-unsupported": ("t/vid",),
        }
        monkeypatch.setattr("lib.generation.generation_worker.PROVIDER_REGISTRY", registry)
        install_catalog(monkeypatch, catalog_of(entries, providers))

    def test_from_env_uses_registry_declared_default(self, monkeypatch):
        self._registry_with_declared_defaults(monkeypatch)
        monkeypatch.delenv("IMAGE_MAX_WORKERS", raising=False)
        monkeypatch.delenv("VIDEO_MAX_WORKERS", raising=False)
        monkeypatch.delenv("AUDIO_MAX_WORKERS", raising=False)

        table = CapacityTable.from_env()

        # Declared video=1 -> take the declared default, not the global default 3
        assert table.get("declared-video", "video") == 1
        # Undeclared image lane of the same provider -> global default 5
        assert table.get("declared-video", "image") == 5
        # Supports audio and declares audio=12 -> take the declared default (above global default 10), upward fallback of the
        # audio lane
        assert table.get("declared-audio", "audio") == 12
        # Provider with no declared default -> global default
        assert table.get("plain-video", "video") == 3
        # Declared an image default but the provider does not support image -> projected to 0 (_lane_limits does not regress)
        assert table.get("declared-unsupported", "image") == 0

    async def test_from_db_declared_default_when_user_unconfigured(self, monkeypatch):
        """User has not configured -> take the registry's declared default (not the global default); undeclared providers still
        use the global default.
        """
        self._registry_with_declared_defaults(monkeypatch)
        self._stub_from_db_sources(monkeypatch, {})

        table = await CapacityTable.from_db()

        assert table.get("declared-video", "video") == 1
        assert table.get("declared-video", "image") == 5
        assert table.get("declared-audio", "audio") == 12
        assert table.get("plain-video", "video") == 3
        assert table.get("declared-unsupported", "image") == 0

    async def test_from_db_user_value_overrides_declared_default(self, monkeypatch):
        """User configured a value -> overrides the registry's declared default."""
        self._registry_with_declared_defaults(monkeypatch)
        self._stub_from_db_sources(monkeypatch, {"declared-video": {"video_max_workers": "4"}})

        table = await CapacityTable.from_db()

        assert table.get("declared-video", "video") == 4

    async def test_from_db_and_from_env_consistent_fallback(self, monkeypatch):
        """Both load paths give the same per-lane results for the same fallback semantics (user not configured)."""
        self._registry_with_declared_defaults(monkeypatch)
        self._stub_from_db_sources(monkeypatch, {})

        db_table = await CapacityTable.from_db()
        env_table = CapacityTable.from_env()

        for pid in ("declared-video", "declared-audio", "plain-video", "declared-unsupported"):
            for lane in ("image", "video", "audio"):
                assert db_table.get(pid, lane) == env_table.get(pid, lane)

    def test_agnes_video_default_one_outranks_active_global_env(self, monkeypatch):
        """Real registry: Agnes's video lane is pinned to 1 at the factory, and a deployment raising the global
        VIDEO_MAX_WORKERS does not lift it.

        This is the 503-avoidance guarantee this slice wants: the declared default beats an active global env (not merely
        the fallback value). It also checks two isolation properties: the declaration only affects the video lane (image
        still follows the global default); the pin is Agnes-specific, so a video provider with no declared default (ark)
        still follows the global env. The mechanism itself (declared default > global, user value > declared default,
        consistent across from_env/from_db) is covered by the synthetic declared-* tests above; here we only pin the wiring
        of the real entry.
        """
        monkeypatch.delenv("IMAGE_MAX_WORKERS", raising=False)
        monkeypatch.setenv("VIDEO_MAX_WORKERS", "5")

        table = CapacityTable.from_env()

        assert table.get("agnes", "video") == 1
        assert table.get("agnes", "image") == 5
        # A video provider with no declared default still follows the global env
        assert table.get("ark", "video") == 5


async def test_worker_start_loads_stored_builtin_and_custom_concurrency(monkeypatch, file_db_factory):
    from lib.config.service import ConfigService
    from lib.db.repositories.custom_provider_repo import CustomProviderRepository
    from lib.generation.generation_worker import GenerationWorker
    from tests.integration.lib.generation.worker_support import stub_executors

    monkeypatch.setenv("IMAGE_MAX_WORKERS", "5")
    async with file_db_factory() as session:
        await ConfigService(session).set_provider_config("openai", "image_max_workers", "1")
        provider = await CustomProviderRepository(session).create_provider(
            display_name="Relay",
            discovery_format="openai",
            base_url="https://relay.invalid/v1",
            api_key="",
            image_max_workers=2,
            models=[{"model_id": "image", "display_name": "Image", "endpoint": "openai-images"}],
        )
        provider_id = provider.provider_id
        await session.commit()
    bind_safe_session_factory(monkeypatch, file_db_factory)
    worker = GenerationWorker(executor=stub_executors.execute, resume_executor=stub_executors.execute_resume)
    await worker.start()
    try:
        assert worker._capacity.get("openai", "image") == 1
        assert worker._capacity.get(provider_id, "image") == 2
        assert worker._capacity.get(provider_id, "video") == 0
    finally:
        await worker.stop()


async def test_worker_start_keeps_env_capacity_and_warns_when_db_unavailable(monkeypatch, caplog):
    from lib.generation.generation_worker import GenerationWorker
    from tests.integration.lib.generation.worker_support import stub_executors

    def unavailable():
        raise RuntimeError("database unavailable")

    bind_safe_session_factory(monkeypatch, unavailable)
    monkeypatch.setenv("IMAGE_MAX_WORKERS", "7")
    worker = GenerationWorker(executor=stub_executors.execute, resume_executor=stub_executors.execute_resume)
    expected = dict(worker._capacity._limits)
    await worker.start()
    try:
        assert worker._capacity._limits == expected
        assert worker._capacity.get("openai", "image") == 7
        assert "keeping current config" in caplog.text
        assert "database unavailable" in caplog.text
    finally:
        await worker.stop()


async def test_concurrent_reload_limits_keeps_latest_db_value(monkeypatch, file_db_factory):
    """并发两次 reload_limits 时读库与替换整体串行，结束后容量表反映最新数据库状态。"""
    import asyncio
    import itertools

    from lib.config.service import ConfigService
    from lib.generation.generation_worker import GenerationWorker
    from tests.integration.lib.generation.worker_support import stub_executors

    async with file_db_factory() as session:
        await ConfigService(session).set_provider_config("openai", "image_max_workers", "1")
        await session.commit()

    first_read_done = asyncio.Event()
    second_entered = asyncio.Event()
    release_first = asyncio.Event()
    call_counter = itertools.count(1)

    class _GatedSessionCtx:
        def __init__(self, index: int) -> None:
            self._index = index
            self._ctx = file_db_factory()

        async def __aenter__(self):
            if self._index == 2:
                second_entered.set()
            return await self._ctx.__aenter__()

        async def __aexit__(self, *exc_info):
            result = await self._ctx.__aexit__(*exc_info)
            if self._index == 1:
                first_read_done.set()
                await release_first.wait()
            return result

    bind_safe_session_factory(monkeypatch, lambda: _GatedSessionCtx(next(call_counter)))
    capacity = CapacityTable.from_env()
    worker = GenerationWorker(
        capacity=capacity,
        executor=stub_executors.execute,
        resume_executor=stub_executors.execute_resume,
    )

    first_reload = asyncio.create_task(worker.reload_limits())
    await first_read_done.wait()

    async with file_db_factory() as session:
        await ConfigService(session).set_provider_config("openai", "image_max_workers", "2")
        await session.commit()

    second_reload = asyncio.create_task(worker.reload_limits())
    second_reload.add_done_callback(lambda _task: release_first.set())
    # 前提：from_db 进入会话前没有 await，让出一次调度即可判别——不串行时第二次重载已进入会话，
    # 串行时它停在锁上、尚未进入会话。from_db 若在开会话前加了 await，须改这里的判别，否则用例会在去锁后仍通过。
    await asyncio.sleep(0)
    if not second_entered.is_set():
        release_first.set()

    await asyncio.gather(first_reload, second_reload)
    assert capacity.get("openai", "image") == 2


async def test_reload_limits_failure_keeps_capacity_and_allows_next_reload(monkeypatch, file_db_factory, caplog):
    """reload_limits 读库失败时保留当前容量表并记录告警，后续重载照常生效。"""
    import itertools
    import logging

    from lib.config.service import ConfigService
    from lib.generation.generation_worker import GenerationWorker
    from tests.integration.lib.generation.worker_support import stub_executors

    async with file_db_factory() as session:
        await ConfigService(session).set_provider_config("openai", "image_max_workers", "2")
        await session.commit()

    monkeypatch.setenv("IMAGE_MAX_WORKERS", "7")
    capacity = CapacityTable.from_env()
    worker = GenerationWorker(
        capacity=capacity,
        executor=stub_executors.execute,
        resume_executor=stub_executors.execute_resume,
    )

    call_counter = itertools.count(1)

    def flaky_session_factory():
        if next(call_counter) == 1:
            raise RuntimeError("database unavailable")
        return file_db_factory()

    bind_safe_session_factory(monkeypatch, flaky_session_factory)

    with caplog.at_level(logging.WARNING, logger="lib.generation.generation_worker"):
        await worker.reload_limits()

    assert capacity.get("openai", "image") == 7
    assert "keeping current config" in caplog.text
    assert "database unavailable" in caplog.text

    await worker.reload_limits()
    assert capacity.get("openai", "image") == 2
