"""API call usage tracking ORM model."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import JSON, BigInteger, Boolean, DateTime, Float, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from lib.db.base import Base, TimestampMixin, UserOwnedMixin


class ApiCall(TimestampMixin, UserOwnedMixin, Base):
    __tablename__ = "api_calls"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    project_name: Mapped[str] = mapped_column(String, nullable=False)
    call_type: Mapped[str] = mapped_column(String, nullable=False)
    model: Mapped[str] = mapped_column(String, nullable=False)
    prompt: Mapped[str | None] = mapped_column(Text)
    resolution: Mapped[str | None] = mapped_column(String)
    duration_seconds: Mapped[int | None] = mapped_column(Integer)
    aspect_ratio: Mapped[str | None] = mapped_column(String)
    # Only meaningful for video calls; NULL if the caller does not declare it, no default filled in for non-video rows.
    generate_audio: Mapped[bool | None] = mapped_column(Boolean)
    status: Mapped[str] = mapped_column(String, nullable=False, server_default="pending")
    error_message: Mapped[str | None] = mapped_column(Text)
    # Machine-stable form of the failure reason (error code + params) for the frontend to render in the current language; error_message keeps the original text.
    error_code: Mapped[str | None] = mapped_column(String)
    error_params: Mapped[object | None] = mapped_column(JSON, nullable=True)
    output_path: Mapped[str | None] = mapped_column(Text)
    segment_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    # The generation task this call serves; calls without a task (the four text uses, assistant sessions, endpoint test runs) leave it empty and purpose explains the origin.
    task_id: Mapped[str | None] = mapped_column(String, nullable=True)
    purpose: Mapped[str | None] = mapped_column(String, nullable=True)
    # The client (caller label) this call was made for: the source of the task it serves, else the client of the scope
    # that made it (lib/billing/call_client.py); NULL for rows written before the column existed and for Agent turns.
    client: Mapped[str | None] = mapped_column(String, nullable=True)
    session_id: Mapped[str | None] = mapped_column(String, nullable=True)
    # Inputs sent with this call: reference images [{path, label, role}], first / last frame, voice, request params not given their own column;
    # paths are project-relative (see input normalisation in lib/generation/media_generator.py).
    inputs: Mapped[object | None] = mapped_column(JSON, nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    duration_ms: Mapped[int | None] = mapped_column(BigInteger)
    retry_count: Mapped[int] = mapped_column(Integer, server_default="0")
    # NULL means unpriced, distinct from 0 (priced at zero); totals only count non-NULL rows greater than 0. The server
    # default 0.0 is reserved for freshly started pending rows; on ORM insert a Python-side None is replaced by the
    # default, so to write NULL use sqlalchemy.null(); UPDATE is not affected.
    cost_amount: Mapped[float | None] = mapped_column(Float, nullable=True, server_default="0.0")
    currency: Mapped[str] = mapped_column(String, server_default="USD")
    provider: Mapped[str] = mapped_column(String, server_default="gemini")
    usage_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    input_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    output_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    image_input_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    image_output_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    text_input_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    text_output_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_provider_response: Mapped[object | None] = mapped_column(JSON, nullable=True)
    unpriced_reason: Mapped[str | None] = mapped_column(String, nullable=True)
    # input_tokens still records total input (incl. cache); uncached input = input_tokens - cache read - both cache write tiers.
    cache_read_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cache_write_5m_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cache_write_1h_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    __table_args__ = (
        Index("idx_api_calls_project_name", "project_name"),
        Index("idx_api_calls_call_type", "call_type"),
        Index("idx_api_calls_status", "status"),
        Index("idx_api_calls_started_at", "started_at"),
        Index("idx_api_calls_task_id", "task_id"),
        # ``GET /usage/records?updated_since=`` (a call changes when it finishes). / 调用在结束时变化。
        Index("idx_api_calls_finished_at", "finished_at"),
    )
