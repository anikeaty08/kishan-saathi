"""Two-way telephone calling: trigger outbound calls and serve ElevenLabs'
webhooks (post-call transcription, and the Custom-LLM endpoint that routes
every live conversational turn through the Saathi Agent).

The two webhook routes carry no farmer JWT — ElevenLabs calls them directly
— so they are intentionally mounted outside ``/api/v1`` (like ``/health``)
and authenticate with ElevenLabs' own signing schemes instead. See
``app/modules/voice/calls_dependencies.py``.
"""

import json
import time
import uuid
from collections.abc import AsyncIterator
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse

from app.core.errors import ApplicationError
from app.modules.users.dependencies import get_current_farmer_id
from app.modules.voice.calls_dependencies import (
    get_voice_calling_service,
    require_elevenlabs_shared_secret,
    require_post_call_signature_header,
)
from app.modules.voice.calls_schemas import StartCallRequest, StartCallResponse
from app.modules.voice.calls_service import VoiceCallingService

router = APIRouter(prefix="/voice/calls", tags=["saathi-voice-calling"])
webhook_router = APIRouter(prefix="/webhooks/elevenlabs", tags=["saathi-voice-calling"])

FarmerId = Annotated[UUID, Depends(get_current_farmer_id)]
Service = Annotated[VoiceCallingService, Depends(get_voice_calling_service)]


@router.post("", response_model=StartCallResponse)
async def start_call(
    data: StartCallRequest,
    farmer_id: FarmerId,
    service: Service,
) -> StartCallResponse:
    """Have Saathi call the authenticated farmer's own registered number."""

    return await service.start_outbound_call(farmer_id, data.chat_id)


@webhook_router.post("/post-call", status_code=200)
async def post_call_webhook(
    request: Request,
    elevenlabs_signature: Annotated[str, Depends(require_post_call_signature_header)],
    service: Annotated[VoiceCallingService, Depends(get_voice_calling_service)],
) -> dict[str, str]:
    raw_body = await request.body()
    await service.handle_post_call_webhook(
        raw_body=raw_body, signature_header=elevenlabs_signature
    )
    return {"status": "received"}


@webhook_router.post(
    "/custom-llm",
    dependencies=[Depends(require_elevenlabs_shared_secret)],
)
async def custom_llm_turn(request: Request, service: Service) -> StreamingResponse:
    """OpenAI Chat-Completions-compatible endpoint for one conversational turn.

    See https://elevenlabs.io/docs/agents-platform/customization/llm/custom-llm:
    the response must be ``text/event-stream`` carrying
    ``chat.completion.chunk``-shaped JSON, ending with ``data: [DONE]``.
    """

    try:
        body = await request.json()
    except ValueError as exc:
        raise ApplicationError(
            code="VOICE_CALL_CUSTOM_LLM_PAYLOAD_INVALID", status_code=400
        ) from exc
    if not isinstance(body, dict):
        raise ApplicationError(code="VOICE_CALL_CUSTOM_LLM_PAYLOAD_INVALID", status_code=400)
    messages = body.get("messages")
    if not isinstance(messages, list):
        raise ApplicationError(code="VOICE_CALL_CUSTOM_LLM_PAYLOAD_INVALID", status_code=400)
    extra_body = body.get("elevenlabs_extra_body")
    raw_model = body.get("model")
    model = raw_model if isinstance(raw_model, str) else "saathi-agent"

    result = await service.generate_reply(
        extra_body=extra_body if isinstance(extra_body, dict) else {},
        messages=messages,
    )
    return StreamingResponse(
        _sse_chat_completion(model=model, text=result.reply_text),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
    )


async def _sse_chat_completion(*, model: str, text: str) -> AsyncIterator[bytes]:
    completion_id = f"chatcmpl-{uuid.uuid4().hex}"
    created = int(time.time())

    def _chunk(delta: dict[str, Any], finish_reason: str | None) -> bytes:
        payload = {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
        }
        return f"data: {json.dumps(payload)}\n\n".encode()

    yield _chunk({"role": "assistant", "content": text}, None)
    yield _chunk({}, "stop")
    yield b"data: [DONE]\n\n"
