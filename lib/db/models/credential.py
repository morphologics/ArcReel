"""Provider credential ORM model."""

from __future__ import annotations

from sqlalchemy import Boolean, Index, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column

from lib.db.base import Base, TimestampMixin
from lib.infra.data_root_layout import DataRootLayout


class ProviderCredential(TimestampMixin, Base):
    """Provider credential. Each provider can have several credentials, at most one of them is_active=True."""

    __tablename__ = "provider_credential"
    __table_args__ = (
        Index("ix_provider_credential_provider", "provider"),
        Index(
            "uq_provider_credential_one_active",
            "provider",
            unique=True,
            sqlite_where=text("is_active = 1"),
            postgresql_where=text("is_active"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    api_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    credentials_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    base_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Typed columns named by registry key, for built-in providers that need two secret strings (Kling's access_key +
    # secret_key, JWT HS256 auth). Sparse columns that are always NULL except for Kling (see ADR 0037).
    access_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    secret_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    def credentials_file(self) -> str | None:
        """Credentials file location: Vertex credentials are derived from the id via the data root layout; if no file is at the derived location, fall back to the recorded path."""
        if self.provider == "gemini-vertex":
            derived = DataRootLayout.current().vertex_credential_path(self.id)
            if derived.is_file():
                return str(derived)
        return self.credentials_path

    def overlay_config(self, config: dict[str, str]) -> dict[str, str]:
        """Merge the credential fields into the config dict and return the modified config.

        Column names are the config dict keys (registry key name = form field name = backend constructor argument name =
        config key, the same name throughout with no translation layer; see ADR 0037).
        """
        if self.api_key:
            config["api_key"] = self.api_key
        if credentials_file := self.credentials_file():
            config["credentials_path"] = credentials_file
        if self.base_url:
            config["base_url"] = self.base_url
        if self.access_key:
            config["access_key"] = self.access_key
        if self.secret_key:
            config["secret_key"] = self.secret_key
        return config
