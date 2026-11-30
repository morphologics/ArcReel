"""AssetRepository: async CRUD for global asset library entries and their derivative sub-table."""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy import Select, delete, func, select

from lib.db.models.asset import Asset, AssetDerivative
from lib.db.repositories.base import BaseRepository


def _match_name[S: Select](stmt: S, q: str | None) -> S:
    """Search condition shared by list and count: name literally contains ``q``, case-insensitive for ordinary Unicode letters.

    ``icontains`` compiles to ILIKE on PostgreSQL and compares lower() of both sides on SQLite; SQLite connections
    register a Unicode lower; locale-specific folding may still differ. ``autoescape`` makes ``%`` and ``_`` match literally.
    """
    return stmt.where(Asset.name.icontains(q, autoescape=True)) if q else stmt


class AssetRepository(BaseRepository):
    async def create(
        self,
        *,
        type: str,
        name: str,
        description: str = "",
        voice_style: str = "",
        image_path: str | None = None,
        audio_path: str | None = None,
        source_project: str | None = None,
        asset_id: str | None = None,
        **image_fields: Any,
    ) -> Asset:
        """新建一条资产；``image_fields`` 是 ``image_path`` 之外的图片内容列（摘要、内容身份、远端定位）。

        ``asset_id`` 缺省时生成；图片先于条目保存、引用要登记在条目名下的调用方预先定下它。
        """
        asset = Asset(
            id=asset_id or str(uuid.uuid4()),
            type=type,
            name=name,
            description=description,
            voice_style=voice_style,
            image_path=image_path,
            audio_path=audio_path,
            source_project=source_project,
            **image_fields,
        )
        self.session.add(asset)
        await self.session.flush()
        return asset

    async def get_by_id(self, asset_id: str) -> Asset | None:
        return (await self.session.execute(select(Asset).where(Asset.id == asset_id))).scalar_one_or_none()

    async def get_by_type_name(self, type: str, name: str) -> Asset | None:
        return (
            await self.session.execute(select(Asset).where(Asset.type == type, Asset.name == name))
        ).scalar_one_or_none()

    async def get_by_ids(self, asset_ids: list[str]) -> list[Asset]:
        if not asset_ids:
            return []
        return list((await self.session.execute(select(Asset).where(Asset.id.in_(asset_ids)))).scalars())

    async def list(
        self,
        *,
        type: str | None,
        q: str | None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[Asset]:
        stmt = _match_name(select(Asset), q)
        if type:
            stmt = stmt.where(Asset.type == type)
        # id as tie-breaker: entries with the same update time keep their order across queries, so offset pagination neither repeats nor skips
        stmt = stmt.order_by(Asset.updated_at.desc(), Asset.id.desc()).limit(limit).offset(offset)
        return list((await self.session.execute(stmt)).scalars())

    async def count_by_type(self, *, q: str | None) -> dict[str, int]:
        """Count entries whose name matches ``q`` per type; types with no matching entries are absent from the result."""
        stmt = _match_name(select(Asset.type, func.count()), q).group_by(Asset.type)
        return dict((await self.session.execute(stmt)).tuples().all())

    async def update(self, asset_id: str, **fields: Any) -> Asset:
        asset = await self.get_by_id(asset_id)
        if asset is None:
            raise ValueError(f"Asset not found: {asset_id}")
        for k, v in fields.items():
            setattr(asset, k, v)
        await self.session.flush()
        return asset

    async def delete(self, asset_id: str) -> None:
        asset = await self.get_by_id(asset_id)
        if asset:
            # Delete derivative rows explicitly instead of relying on FK CASCADE: cascade only works on connections with the foreign_keys
            # pragma on; the app engine always enables it (engine.py), but scripts or external tools connecting directly are not guaranteed to.
            await self.session.execute(delete(AssetDerivative).where(AssetDerivative.asset_id == asset_id))
            await self.session.delete(asset)
            await self.session.flush()

    async def exists(self, type: str, name: str) -> bool:
        return await self.get_by_type_name(type, name) is not None

    async def list_derivatives(self, asset_id: str) -> list[AssetDerivative]:
        """Read all derivatives of one asset, sorted by registered name."""
        stmt = select(AssetDerivative).where(AssetDerivative.asset_id == asset_id).order_by(AssetDerivative.name)
        return list((await self.session.execute(stmt)).scalars())

    async def list_derivatives_by_asset_ids(self, asset_ids: Sequence[str]) -> dict[str, list[AssetDerivative]]:
        """Query derivatives of many assets at once, grouped by ``asset_id``; assets without derivatives are absent from the result.

        A list page can show over a hundred assets; querying one by one would degrade into N+1 round trips.
        """
        if not asset_ids:
            return {}
        stmt = (
            select(AssetDerivative)
            .where(AssetDerivative.asset_id.in_(asset_ids))
            .order_by(AssetDerivative.asset_id, AssetDerivative.name)
        )
        grouped: dict[str, list[AssetDerivative]] = {}
        for row in (await self.session.execute(stmt)).scalars():
            grouped.setdefault(row.asset_id, []).append(row)
        return grouped

    async def replace_derivatives(
        self,
        asset_id: str,
        derivatives: Sequence[tuple[str, str, str | None]],
        image_fields: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> list[AssetDerivative]:
        """把一条资产的衍生整表换成给定的 ``(名, 描述, 图片相对路径)`` 序列。

        ``image_fields`` 按衍生名给出图片路径之外的图片内容列（摘要、内容身份、远端定位）。

        衍生随本体整套进出资产库，没有逐条增删的入口；覆盖入库即整表替换。删除旧行留给
        调用方在同一事务里提交，旧行指向的图片文件由调用方在 commit 后清理。
        """
        await self.session.execute(delete(AssetDerivative).where(AssetDerivative.asset_id == asset_id))
        rows = [
            AssetDerivative(
                id=str(uuid.uuid4()),
                asset_id=asset_id,
                name=name,
                description=description,
                image_path=image_path,
                **(image_fields or {}).get(name, {}),
            )
            for name, description, image_path in derivatives
        ]
        self.session.add_all(rows)
        await self.session.flush()
        return rows
