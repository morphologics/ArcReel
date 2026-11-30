"""Asset ORM: entries of the global asset library."""

from __future__ import annotations

from typing import Any

from sqlalchemy import JSON, ForeignKey, Index, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from lib.db.base import Base, TimestampMixin


class GlobalImageColumns:
    """库里一张图片的内容事实，见 ``lib.material.global_library``。

    ``image_digest`` 是库存储文件的裸 sha256；``image_content_id`` 是这张图片在全局资产库里的内容身份，
    供应商素材关联与正式对象引用以它为键（持有方为条目键 ``library_holder(asset_id)``），换图时重新生成；
    ``image_storage`` 是远端持久定位（``ObjectLocator.to_record()`` 的形状），有它时 ``image_path`` 只是工作文件。
    三列都为空的存量行按本地文件解释。
    """

    image_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    image_content_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    image_storage: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)


class Asset(GlobalImageColumns, TimestampMixin, Base):
    __tablename__ = "assets"
    __table_args__ = (
        UniqueConstraint("type", "name", name="uq_asset_type_name"),
        Index("ix_asset_type", "type"),
        Index("ix_asset_name", "name"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    type: Mapped[str] = mapped_column(String(32), nullable=False)  # character/scene/prop
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str] = mapped_column(Text, default="", nullable=False)
    voice_style: Mapped[str] = mapped_column(Text, default="", nullable=False)
    image_path: Mapped[str | None] = mapped_column(String(500), nullable=True)
    audio_path: Mapped[str | None] = mapped_column(String(500), nullable=True)
    source_project: Mapped[str | None] = mapped_column(String(200), nullable=True)


class AssetDerivative(GlobalImageColumns, TimestampMixin, Base):
    """Derivatives attached to a character asset in the global asset library (see ``docs/adr/0072``).

    Derivatives move in and out of the asset library together with the base asset: ``from-project`` writes the
    derivative table of the character entry together with sheets into this table, and ``apply-to-project`` writes them
    back into the target project's character entry and to disk. Names are unique only within the owning asset, the same
    rule as the project's derivative table.
    """

    __tablename__ = "asset_derivatives"
    __table_args__ = (
        UniqueConstraint("asset_id", "name", name="uq_asset_derivative_asset_name"),
        Index("ix_asset_derivative_asset_id", "asset_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    asset_id: Mapped[str] = mapped_column(String(36), ForeignKey("assets.id", ondelete="CASCADE"), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str] = mapped_column(Text, default="", nullable=False)
    image_path: Mapped[str | None] = mapped_column(String(500), nullable=True)
