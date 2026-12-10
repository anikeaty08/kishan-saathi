"""A cross-replica lease for one active in-app call per farmer."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import DateTime, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base


class RealtimeVoiceLease(Base):
    __tablename__ = "realtime_voice_leases"

    farmer_id: Mapped[UUID] = mapped_column(
        ForeignKey("farmer_profiles.id", ondelete="CASCADE"), primary_key=True
    )
    chat_id: Mapped[UUID] = mapped_column(ForeignKey("chat_sessions.id", ondelete="CASCADE"))
    call_id: Mapped[UUID] = mapped_column(unique=True)
    provider_id: Mapped[str | None] = mapped_column(String(128))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    input_item_id: Mapped[str | None] = mapped_column(String(128))
    review_message_id: Mapped[UUID | None]
    turn_failed: Mapped[bool] = mapped_column(default=False)
