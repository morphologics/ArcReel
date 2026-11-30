"""Custom call endpoint ORM model."""

from __future__ import annotations

from typing import Any

from sqlalchemy import JSON, String
from sqlalchemy.orm import Mapped, mapped_column

from lib.db.base import Base, TimestampMixin


class CustomEndpoint(TimestampMixin, Base):
    """A call endpoint definition imported or created manually by the user.

    The whole ``definition`` JSON is the single source of truth; the other columns are read-only mirrors derived from the
    definition on write, letting the DB layer filter and sort without parsing JSON (``docs/adr/0067``). Mirror columns
    cannot be edited independently: renaming means changing ``meta.name``, changing the protocol means changing the definition itself.

    Global entity without a user dimension (like :class:`~lib.db.models.custom_provider.CustomProvider`).
    ``display_name`` has no unique constraint: duplicate imports are a hint, not a rejection; lineage is decided by
    ``meta.author + meta.name`` and handled by the client.
    """

    __tablename__ = "custom_endpoint"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    definition: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    # Container type, from definition.kind (declarative / comfyui; Python plugins are a reserved slot for a separate topic)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    schema_version: Mapped[str] = mapped_column(String(32), nullable=False)
    media_type: Mapped[str] = mapped_column(String(16), nullable=False)
    display_name: Mapped[str] = mapped_column(String(128), nullable=False)  # ← definition.meta.name
