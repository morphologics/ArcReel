"""Custom provider ORM models."""

from __future__ import annotations

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy import text as sa_text
from sqlalchemy.orm import Mapped, mapped_column

from lib.db.base import Base, TimestampMixin


class CustomProvider(TimestampMixin, Base):
    """User-defined AI provider."""

    __tablename__ = "custom_provider"
    # Kept in sync with the add-column migration: the three concurrency limit columns are forced ≥1 at the DB level, so
    # neither direct repo writes nor manual SQL can write 0 or negatives; NULL = unset, fall back to default. 0 is not a
    # valid user input, only an internal CapacityTable "lane not supported" sentinel (produced in memory by the lane projection, never written back to these columns).
    __table_args__ = (
        CheckConstraint(
            "image_max_workers IS NULL OR image_max_workers >= 1",
            name="ck_custom_provider_image_max_workers_positive",
        ),
        CheckConstraint(
            "video_max_workers IS NULL OR video_max_workers >= 1",
            name="ck_custom_provider_video_max_workers_positive",
        ),
        CheckConstraint(
            "audio_max_workers IS NULL OR audio_max_workers >= 1",
            name="ck_custom_provider_audio_max_workers_positive",
        ),
        # Deleted provider IDs are not recycled: provider_id (custom-<id>) lands in failure records and usage, and reuse would misattribute
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    display_name: Mapped[str] = mapped_column(String(128), nullable=False)
    discovery_format: Mapped[str] = mapped_column(String(32), nullable=False)  # "openai" | "google"
    base_url: Mapped[str] = mapped_column(Text, nullable=False)
    api_key: Mapped[str] = mapped_column(Text, nullable=False)  # sensitive, masked in API responses
    # Typed concurrency limit columns named by lane; NULL = unset -> capacity loading falls back to the global default.
    # Custom providers are not in the built-in registry, so there is no declared default layer; fallback is two layers (user column value -> global default).
    image_max_workers: Mapped[int | None] = mapped_column(Integer, nullable=True)
    video_max_workers: Mapped[int | None] = mapped_column(Integer, nullable=True)
    audio_max_workers: Mapped[int | None] = mapped_column(Integer, nullable=True)

    @property
    def provider_id(self) -> str:
        from lib.custom_provider import make_provider_id

        return make_provider_id(self.id)


class CustomProviderModel(TimestampMixin, Base):
    """Model configuration under a custom provider."""

    __tablename__ = "custom_provider_model"
    __table_args__ = (
        UniqueConstraint("provider_id", "model_id", name="uq_custom_provider_model"),
        Index("ix_custom_provider_model_provider_id", "provider_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    provider_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("custom_provider.id", ondelete="CASCADE"), nullable=False
    )
    model_id: Mapped[str] = mapped_column(String(128), nullable=False)
    display_name: Mapped[str] = mapped_column(String(128), nullable=False)
    endpoint: Mapped[str] = mapped_column(String(32), nullable=False)  # ENDPOINT_REGISTRY key
    is_default: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    resolution: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Model-level capability overrides, sparse dict, key names aligned with VideoCapabilities field names. NULL or key missing =
    # follow the system verdict; no hard-coded list of capability dimensions in the schema, open to new dimensions without
    # migrations. Merge semantics live solely in lib.custom_provider.capabilities.
    capability_overrides: Mapped[dict[str, object] | None] = mapped_column(JSON, nullable=True)
    # Path overrides: call endpoint request name -> full replacement path (docs/adr/0101). NULL = all default endpoint paths;
    # cleared by the writer when the call endpoint changes; request names no longer in the endpoint definition are ignored on read and execution.
    path_overrides: Mapped[dict[str, str] | None] = mapped_column(JSON, nullable=True)
    # Provider model multiplier (docs/adr/0100): multiplied with the provider multiplier and applied to this model's whole reference cost; default 1.
    multiplier: Mapped[float] = mapped_column(Float, nullable=False, default=1.0, server_default=sa_text("1"))
    # Entry binding (docs/adr/0105): the model entry the user chose for this model, stored as "model vendor/official model name", media type from the call endpoint.
    # NULL = look up by name; when the bound entry is no longer in the catalogue, also fall back to lookup by name.
    entry_binding: Mapped[str | None] = mapped_column(String(255), nullable=True)
