"""Behaviour of the video generation entry precheck ``require_video_bucket_capability``:

- resolution result lacks capabilities the bucket needs / dangling reference -> ``BadRequestError`` (carrying
  the errors catalog key and params);
- referenced model not in the provider list -> ``ModelNotInCatalogError`` raised as is, the app-level handler
  returns 400;
- other resolution failures (no provider configured) -> allowed; non-capability failures are not escalated to
  submit-time refusals.
"""

from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lib.catalog.errors import ModelNotInCatalogError
from lib.config.service import ConfigService
from lib.infra.api_errors import BadRequestError
from server.routers._validators import require_video_bucket_capability
from tests.fakes import bind_session_factory


async def _set_default_video_backend(factory: async_sessionmaker[AsyncSession], value: str) -> None:
    async with factory() as session:
        await ConfigService(session).set_setting("default_video_backend", value)
        await session.commit()


class TestRequireVideoBucketCapability:
    async def test_missing_r2v_capability_maps_to_bad_request(self, db_factory, monkeypatch):
        await _set_default_video_backend(db_factory, "minimax/MiniMax-Hailuo-2.3")
        bind_session_factory(monkeypatch, db_factory)

        with pytest.raises(BadRequestError) as exc_info:
            await require_video_bucket_capability({}, "r2v")

        assert exc_info.value.key == "video_capability_missing_r2v"
        assert exc_info.value.params == {"provider": "minimax", "model": "MiniMax-Hailuo-2.3"}

    async def test_project_r2v_bucket_overrides_incapable_default(self, db_factory, monkeypatch):
        """With an r2v bucket configured, reference-to-video uses the bucket's model: the default model lacking
        reference-image capability no longer blocks.
        """
        await _set_default_video_backend(db_factory, "minimax/MiniMax-Hailuo-2.3")
        bind_session_factory(monkeypatch, db_factory)

        # # Precheck pass returns None silently
        assert (
            await require_video_bucket_capability({"video_provider_r2v": "dashscope/happyhorse-1.1-r2v"}, "r2v") is None
        )

    async def test_no_provider_configured_passes_through(self, db_factory, monkeypatch):
        """No provider configured (auto inference fails) -> allowed to enqueue; the worker surfaces it in the task panel."""
        bind_session_factory(monkeypatch, db_factory)

        assert await require_video_bucket_capability({}, "i2v") is None

    async def test_bare_builtin_provider_without_video_model_is_rejected(self, db_factory, monkeypatch):
        """A bare built-in provider written at project level has no default video model in the catalog: report 're-pick
        the model' at submit time instead of allowing enqueue.
        """
        bind_session_factory(monkeypatch, db_factory)

        with pytest.raises(ModelNotInCatalogError) as exc_info:
            await require_video_bucket_capability({"video_backend": "openai"}, "i2v")

        assert (exc_info.value.provider_id, exc_info.value.media_type) == ("openai", "video")
