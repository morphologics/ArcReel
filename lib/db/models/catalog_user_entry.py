"""User-modified copies of model entries."""

from __future__ import annotations

from sqlalchemy import JSON, Boolean, Integer, String, UniqueConstraint, false
from sqlalchemy.orm import Mapped, mapped_column

from lib.db.base import Base, TimestampMixin


class CatalogUserEntry(TimestampMixin, Base):
    """A model entry modified by the user: a copy of the whole entry, one row per entry (docs/adr/0099).

    A row means this entry stops following official data and only this copy is used; restoring official data deletes
    the row. If official data has no entry with the same identity, the row is a user-created entry. ``entry`` is the
    entry JSON in catalogue data format (``arcreel_catalog_core.dump_entry``), including the price list; validated
    instance-side on load. ``user_created`` marks entries the user created because the model was not in the catalogue:
    when official data later lists an entry with the same identity, it suggests "switch to official data" instead of
    "restore official data" as for edited official entries.
    """

    __tablename__ = "catalog_user_entry"
    __table_args__ = (UniqueConstraint("maker", "name", "media_type", name="uq_catalog_user_entry"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    maker: Mapped[str] = mapped_column(String(128), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    media_type: Mapped[str] = mapped_column(String(16), nullable=False)
    entry: Mapped[dict[str, object]] = mapped_column(JSON, nullable=False)
    user_created: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
