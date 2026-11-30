"""Catalogue data fetched by official sync, and sync status."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, Integer, LargeBinary, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from lib.db.base import Base, TimestampMixin


class CatalogOfficialSync(TimestampMixin, Base):
    """Official sync status, single row only (docs/adr/0103).

    ``catalog`` is the most recently applied data file (JSON in catalogue data format), already supplemented with entries
    deleted upstream whose last version is kept locally; the hash in the manifest file was checked when fetching, and
    loading only runs instance-side parsing. When data was never fetched successfully, ``dataset_version`` and ``catalog``
    are empty. ``last_success_at`` is the time of the last successful check (including when the dataset version had not
    changed); ``last_error`` is the reason the latest check failed, cleared after a successful check.
    """

    __tablename__ = "catalog_official_sync"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    dataset_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    catalog: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
