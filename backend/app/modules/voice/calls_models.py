"""Persistence model for one phone call through ElevenLabs Conversational AI."""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base


class VoiceCallLog(Base):
    """One inbound or outbound Saathi phone call; a durable audit record.

    ``farmer_id`` and ``chat_id`` are nullable because an inbound call from an
    unrecognized number is still logged. The transcript itself lives with
    ElevenLabs; only a bounded summary is retained here (README §6/§11:
    "the call log and transcript are saved").
    """

    __tablename__ = "voice_call_logs"
    __table_args__ = (
        UniqueConstraint(
            "external_conversation_id", name="uq_voice_call_logs_external_conversation"
        ),
        CheckConstraint(
            "direction IN ('inbound', 'outbound')", name="ck_voice_call_logs_direction"
        ),
        CheckConstraint(
            "status IN ('initiated', 'in_progress', 'completed', 'failed')",
            name="ck_voice_call_logs_status",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    farmer_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("farmer_profiles.id", ondelete="SET NULL"), nullable=True, index=True
    )
    chat_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("chat_sessions.id", ondelete="SET NULL"), nullable=True, index=True
    )
    direction: Mapped[str] = mapped_column(String(16), index=True)
    external_conversation_id: Mapped[str] = mapped_column(String(128))
    phone_number: Mapped[str | None] = mapped_column(String(20), nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="initiated", index=True)
    transcript_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
