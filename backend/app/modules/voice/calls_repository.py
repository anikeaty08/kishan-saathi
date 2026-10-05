"""Persistence for phone-call audit records (:class:`VoiceCallLog`)."""

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.voice.calls_models import VoiceCallLog


class VoiceCallRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    def add(self, call: VoiceCallLog) -> None:
        self._session.add(call)

    async def get_by_external_conversation_id(
        self, external_conversation_id: str
    ) -> VoiceCallLog | None:
        result = await self._session.execute(
            select(VoiceCallLog).where(
                VoiceCallLog.external_conversation_id == external_conversation_id
            )
        )
        return result.scalar_one_or_none()

    async def mark_completed(
        self,
        call: VoiceCallLog,
        *,
        status: str,
        transcript_summary: str | None,
        ended_at: datetime,
    ) -> None:
        call.status = status
        call.transcript_summary = transcript_summary
        call.ended_at = ended_at

    async def commit(self) -> None:
        await self._session.commit()
