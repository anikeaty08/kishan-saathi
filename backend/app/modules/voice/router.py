"""Authenticated request-based speech endpoints for Saathi chat."""

from collections.abc import AsyncIterator
from typing import Annotated, cast
from uuid import UUID

from fastapi import APIRouter, Depends, File, Form, Request, Response, UploadFile
from fastapi.responses import StreamingResponse

from app.core.config import Settings
from app.core.dependencies import get_app_settings, get_paid_operation_rate_limiter
from app.core.errors import ApplicationError
from app.core.rate_limits import PaidOperationRateLimiter
from app.modules.users.dependencies import get_current_farmer_id
from app.modules.voice.dependencies import get_voice_service
from app.modules.voice.realtime_service import (
    RealtimeAnswer,
    RealtimeOffer,
    RealtimeStatus,
    RealtimeVoiceService,
)
from app.modules.voice.schemas import VoiceTranscriptionResponse
from app.modules.voice.service import IncomingAudio, VoiceService

router = APIRouter(prefix="/voice", tags=["saathi-voice"])

FarmerId = Annotated[UUID, Depends(get_current_farmer_id)]
Service = Annotated[VoiceService, Depends(get_voice_service)]


def get_realtime_voice(request: Request) -> RealtimeVoiceService:
    return cast(RealtimeVoiceService, request.app.state.realtime_voice)


RealtimeService = Annotated[RealtimeVoiceService, Depends(get_realtime_voice)]


@router.get("/realtime")
async def realtime_availability(farmer_id: FarmerId, service: RealtimeService) -> dict[str, bool]:
    return {"enabled": service.enabled(farmer_id)}


@router.post("/chats/{chat_id}/realtime")
async def start_realtime_call(
    chat_id: UUID, offer: RealtimeOffer, farmer_id: FarmerId, service: RealtimeService
) -> RealtimeAnswer:
    return await service.start(farmer_id, chat_id, offer.sdp)


@router.get("/chats/{chat_id}/realtime/{call_id}")
async def realtime_call_status(
    chat_id: UUID, call_id: UUID, farmer_id: FarmerId, service: RealtimeService
) -> RealtimeStatus:
    return await service.status(farmer_id, chat_id, call_id)


@router.delete("/chats/{chat_id}/realtime/{call_id}", status_code=204)
async def end_realtime_call(
    chat_id: UUID, call_id: UUID, farmer_id: FarmerId, service: RealtimeService
) -> Response:
    await service.end(farmer_id, chat_id, call_id)
    return Response(status_code=204)


@router.post("/chats/{chat_id}/transcriptions", response_model=VoiceTranscriptionResponse)
async def transcribe_chat_audio(
    chat_id: UUID,
    audio: Annotated[UploadFile, File()],
    farmer_id: FarmerId,
    service: Service,
    settings: Annotated[Settings, Depends(get_app_settings)],
    limiter: Annotated[PaidOperationRateLimiter, Depends(get_paid_operation_rate_limiter)],
    language_hint: Annotated[str | None, Form(pattern=r"^[a-z]{2}$")] = None,
) -> VoiceTranscriptionResponse:
    async with limiter.request(farmer_id, "transcription"):
        filename = audio.filename or "recording.m4a"
        content_type = audio.content_type or "application/octet-stream"
        try:
            content = await audio.read(settings.voice_max_audio_bytes + 1)
        finally:
            await audio.close()
        if len(content) > settings.voice_max_audio_bytes:
            raise ApplicationError(code="VOICE_AUDIO_TOO_LARGE", status_code=413)
        return await service.transcribe(
            farmer_id,
            chat_id,
            IncomingAudio(
                filename=filename,
                content_type=content_type,
                content=content,
            ),
            language_hint=language_hint,
        )


@router.get(
    "/chats/{chat_id}/messages/{message_id}/speech",
    operation_id="stream_assistant_message_speech",
)
@router.post(
    "/chats/{chat_id}/messages/{message_id}/speech",
    operation_id="speak_assistant_message",
)
async def speak_assistant_message(
    chat_id: UUID,
    message_id: UUID,
    farmer_id: FarmerId,
    service: Service,
    limiter: Annotated[PaidOperationRateLimiter, Depends(get_paid_operation_rate_limiter)],
    settings: Annotated[Settings, Depends(get_app_settings)],
) -> Response:
    headers = {"Cache-Control": "private, no-store", "X-AI-Generated-Voice": "true"}
    if settings.voice_audio_backend == "openai":
        # The provider verifies the entire clip before any bytes can be released.
        async with limiter.request(farmer_id, "speech"):
            verified = await service.speech(farmer_id, chat_id, message_id)
        return Response(
            content=verified.content,
            media_type=verified.media_type,
            headers={**headers, "X-Voice-Model": verified.model},
        )

    result = await service.speech_stream(farmer_id, chat_id, message_id)

    async def audio() -> AsyncIterator[bytes]:
        async with limiter.request(farmer_id, "speech"):
            async for chunk in result.content:
                yield chunk

    return StreamingResponse(
        content=audio(),
        media_type=result.media_type,
        headers={**headers, "X-Voice-Model": result.model},
    )
