"""Custom provider repository."""

from __future__ import annotations

import logging
from typing import NamedTuple

from sqlalchemy import String, cast, delete, literal, or_, select

from lib.custom_provider import CUSTOM_ENDPOINT_KEY_PREFIX, is_custom_provider, make_provider_id, parse_provider_id
from lib.db.models.config import ProviderConfig
from lib.db.models.custom_endpoint import CustomEndpoint
from lib.db.models.custom_provider import CustomProvider, CustomProviderModel
from lib.db.repositories.base import BaseRepository

logger = logging.getLogger(__name__)


def _media_type_endpoint_filter(media_type: str):
    """Filter endpoints by media type: built-in keys are looked up in the table, custom endpoints read the mirror column of their own row.

    Custom endpoint keys are system-assigned and not in the built-in registry; the media type is written on the mirror
    column ``custom_endpoint.media_type`` (``docs/adr/0067``): whether a workflow produces images or video is up to the
    definition itself and cannot be inferred from the key. Hence match ``ce-<id>`` with the mirror column instead of treating every key prefix as video.
    """
    from lib.custom_provider.endpoints import ENDPOINT_KEYS_BY_MEDIA_TYPE

    builtin = CustomProviderModel.endpoint.in_(ENDPOINT_KEYS_BY_MEDIA_TYPE.get(media_type, ()))
    custom = select(literal(CUSTOM_ENDPOINT_KEY_PREFIX).concat(cast(CustomEndpoint.id, String))).where(
        CustomEndpoint.media_type == media_type
    )
    return or_(builtin, CustomProviderModel.endpoint.in_(custom))


class CustomModelPricing(NamedTuple):
    """Pricing basis of a custom provider model: provider model multiplier, entry binding and call endpoint (docs/adr/0100, 0105).

    Prices are not on the model row: when the model maps to an entry it is priced from the entry's price list, otherwise
    recorded as unpriced. When no model row is found (model deleted, malformed provider id, query error), defaults apply:
    multiplier 1, no binding, no endpoint, still mapping to an entry by model name.
    """

    multiplier: float = 1.0
    entry_binding: str | None = None
    endpoint: str | None = None
    # Raw capability overrides of the model: pre-submit estimates use them to add the capabilities injected at execution, and relaxed dimensions are metered by the request actually sent.
    capability_overrides: object | None = None


_DEFAULT_PRICING = CustomModelPricing()


class CustomProviderRepository(BaseRepository):
    """Custom provider + model CRUD."""

    async def create_provider(
        self,
        display_name: str,
        discovery_format: str,
        base_url: str,
        api_key: str,
        models: list[dict] | None = None,
        *,
        image_max_workers: int | None = None,
        video_max_workers: int | None = None,
        audio_max_workers: int | None = None,
    ) -> CustomProvider:
        """Create a provider, optionally with its model list."""
        provider = CustomProvider(
            display_name=display_name,
            discovery_format=discovery_format,
            base_url=base_url,
            api_key=api_key,
            image_max_workers=image_max_workers,
            video_max_workers=video_max_workers,
            audio_max_workers=audio_max_workers,
        )
        self.session.add(provider)
        await self.session.flush()

        if models:
            for m in models:
                model = CustomProviderModel(provider_id=provider.id, **m)
                self.session.add(model)
            await self.session.flush()

        return provider

    async def get_provider(self, provider_id: int) -> CustomProvider | None:
        stmt = select(CustomProvider).where(CustomProvider.id == provider_id)
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def list_providers(self) -> list[CustomProvider]:
        stmt = select(CustomProvider).order_by(CustomProvider.id)
        result = await self.session.execute(stmt)
        return list(result.scalars())

    async def update_provider(self, provider_id: int, **kwargs) -> CustomProvider | None:
        """Update provider fields. Returns the updated object, or None if it does not exist."""
        provider = await self.get_provider(provider_id)
        if provider is None:
            return None
        for key, value in kwargs.items():
            setattr(provider, key, value)
        return provider

    async def delete_provider(self, provider_id: int) -> None:
        """Delete a provider with all its models and the provider settings recorded under it (e.g. provider multiplier).

        Models are deleted explicitly instead of relying on FK CASCADE: cascade only works on connections with the
        foreign_keys pragma on; the app engine always enables it (engine.py), but scripts or external tools connecting
        directly are not guaranteed to; explicit deletion does not depend on connection config. Provider settings are stored
        in ``provider_config`` under ``custom-<id>``, and the id may be reused by a new provider, so they must be deleted too.
        """
        await self.session.execute(delete(CustomProviderModel).where(CustomProviderModel.provider_id == provider_id))
        await self.session.execute(
            delete(ProviderConfig).where(ProviderConfig.provider == make_provider_id(provider_id))
        )
        await self.session.execute(delete(CustomProvider).where(CustomProvider.id == provider_id))
        await self.session.flush()

    async def list_models(self, provider_id: int) -> list[CustomProviderModel]:
        stmt = (
            select(CustomProviderModel)
            .where(CustomProviderModel.provider_id == provider_id)
            .order_by(CustomProviderModel.id)
        )
        result = await self.session.execute(stmt)
        return list(result.scalars())

    async def replace_models(self, provider_id: int, models: list[dict]) -> list[CustomProviderModel]:
        """Delete old models and insert the new list. Returns the newly created models."""
        await self.session.execute(delete(CustomProviderModel).where(CustomProviderModel.provider_id == provider_id))
        new_models = []
        for m in models:
            model = CustomProviderModel(provider_id=provider_id, **m)
            self.session.add(model)
            new_models.append(model)
        await self.session.flush()
        return new_models

    async def delete_model(self, model_id: int) -> None:
        """Delete a single model."""
        await self.session.execute(delete(CustomProviderModel).where(CustomProviderModel.id == model_id))
        await self.session.flush()

    async def list_all_enabled_models(self) -> list[CustomProviderModel]:
        """Get all enabled models across all providers."""
        stmt = (
            select(CustomProviderModel)
            .where(CustomProviderModel.is_enabled)
            .order_by(CustomProviderModel.provider_id, CustomProviderModel.id)
        )
        result = await self.session.execute(stmt)
        return list(result.scalars())

    async def list_providers_with_models(self) -> list[tuple[CustomProvider, list[CustomProviderModel]]]:
        """Get all providers with their models in only 2 queries."""
        providers = await self.list_providers()
        if not providers:
            return []
        provider_ids = [p.id for p in providers]
        stmt = (
            select(CustomProviderModel)
            .where(CustomProviderModel.provider_id.in_(provider_ids))
            .order_by(CustomProviderModel.provider_id, CustomProviderModel.id)
        )
        result = await self.session.execute(stmt)
        all_models = list(result.scalars())

        models_by_provider: dict[int, list[CustomProviderModel]] = {p.id: [] for p in providers}
        for m in all_models:
            models_by_provider.setdefault(m.provider_id, []).append(m)
        return [(p, models_by_provider.get(p.id, [])) for p in providers]

    async def list_enabled_models_by_media_type(self, media_type: str) -> list[CustomProviderModel]:
        """Get enabled models of the given media type across all providers.

        Media type is judged by :func:`_media_type_endpoint_filter`: built-in keys via the table, ``ce-`` rows read their own
        mirror column, since whether a ComfyUI workflow produces images or video cannot be inferred from the key.
        """
        stmt = (
            select(CustomProviderModel)
            .where(
                _media_type_endpoint_filter(media_type),
                CustomProviderModel.is_enabled,
            )
            .order_by(CustomProviderModel.id)
        )
        result = await self.session.execute(stmt)
        return list(result.scalars())

    async def get_model_by_ids(
        self, provider_id: int, model_id: str, *, media_type: str | None = None
    ) -> CustomProviderModel | None:
        """Get a model by provider ID and model ID."""
        stmt = select(CustomProviderModel).where(
            CustomProviderModel.provider_id == provider_id,
            CustomProviderModel.model_id == model_id,
        )
        if media_type is not None:
            stmt = stmt.where(_media_type_endpoint_filter(media_type))
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def resolve_pricing(self, provider: str, model: str) -> CustomModelPricing:
        """读自定义供应商模型的计价依据，供记账与预估两侧共用，杜绝同源复刻的口径漂移。

        非自定义供应商 / 畸形 provider id / 查询异常 / 查无模型均降级为默认值，绝不抛错。

        记账按实际调用的模型计价，与模型当前的启用状态无关。
        """
        if not is_custom_provider(provider):
            return _DEFAULT_PRICING
        try:
            # SAVEPOINT isolation: a query error only rolls back to here and does not pollute the settlement UPDATE/commit the caller
            # (e.g. usage_repo._settle) runs afterwards on the same session.
            async with self.session.begin_nested():
                row = await self.get_model_by_ids(parse_provider_id(provider), model or "")
        except Exception:
            logger.debug("Custom provider model lookup failed provider=%s model=%s", provider, model, exc_info=True)
            return _DEFAULT_PRICING
        if row is None:
            return _DEFAULT_PRICING
        return CustomModelPricing(row.multiplier, row.entry_binding, row.endpoint, row.capability_overrides)

    async def list_default_models(self, provider_id: int, media_type: str) -> list[CustomProviderModel]:
        """All default enabled models of the given provider + media type, ordered by id.

        Media type is judged as in :meth:`list_enabled_models_by_media_type`.

        Returns a list rather than one row: image defaults are slotted per task-type bucket, and the save-time uniqueness check
        judges exclusivity by image capability set (one default each for t2i and i2i is allowed), so several rows of the same
        media type can be default at once. Picking the single row per bucket is done by ``lib.custom_provider.default_models``; the fetch layer does not choose.
        """
        stmt = (
            select(CustomProviderModel)
            .where(
                CustomProviderModel.provider_id == provider_id,
                _media_type_endpoint_filter(media_type),
                CustomProviderModel.is_default,
                CustomProviderModel.is_enabled,
            )
            .order_by(CustomProviderModel.id)
        )
        result = await self.session.execute(stmt)
        return list(result.scalars())
