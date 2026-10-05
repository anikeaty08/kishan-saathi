"""Two-way telephone calling: orchestrates the ElevenLabs calling provider,
the call-log repository, and the same Saathi Agent used for text and in-app
voice chat.

Design notes (see also ``app/integrations/audio/elevenlabs_calls.py``):

- An outbound call carries ``farmer_id``/``chat_id`` in
  ``custom_llm_extra_body``, set once at call start. ElevenLabs forwards it
  verbatim as ``elevenlabs_extra_body`` on every turn of that call, which is
  how :meth:`generate_reply` knows which farmer and chat a turn belongs to
  without any farmer JWT (the custom-LLM endpoint carries none).
- ``custom_llm_extra_body`` is static for the whole call and has no
  per-caller mechanism for genuinely unsolicited inbound calls, so an
  inbound call that never went through :meth:`start_outbound_call` has no
  reliable way to resolve a farmer identity from this payload alone. Such
  turns get a safe, stateless, non-personalized reply rather than reusing
  any farmer's owned chat history — never a guess at whose data to show.
"""

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

import structlog

from app.core.config import Settings
from app.core.errors import ApplicationError
from app.integrations.audio.calls_provider import CallingProvider
from app.modules.chats.repository import ChatRepository
from app.modules.chats.schemas import ChatCreate, ChatMessageCreate
from app.modules.chats.service import ChatService
from app.modules.users.repository import UserRepositoryPort
from app.modules.users.schemas import SupportedLanguage
from app.modules.voice.calls_models import VoiceCallLog
from app.modules.voice.calls_repository import VoiceCallRepository
from app.modules.voice.calls_schemas import StartCallResponse

_FALLBACK_REPLY = (
    "I couldn't match this call to a Kishan Saathi account, so I can't share "
    "farm-specific advice on this line yet. Please open the Kishan Saathi app "
    "to register your phone number, then call back."
)

logger = structlog.get_logger("voice_calling")


@dataclass(frozen=True, slots=True)
class CustomLlmTurnResult:
    reply_text: str


class VoiceCallingService:
    def __init__(
        self,
        *,
        settings: Settings,
        provider: CallingProvider,
        calls: VoiceCallRepository,
        chats: ChatRepository,
        chat_service: ChatService,
        users: UserRepositoryPort,
    ) -> None:
        self._settings = settings
        self._provider = provider
        self._calls = calls
        self._chats = chats
        self._chat_service = chat_service
        self._users = users

    async def start_outbound_call(
        self, farmer_id: UUID, chat_id: UUID | None
    ) -> StartCallResponse:
        farmer = await self._users.get_by_id(farmer_id)
        if farmer is None or not farmer.phone_number:
            raise ApplicationError(code="VOICE_CALL_PHONE_NUMBER_NOT_SET", status_code=422)
        if chat_id is not None:
            chat = await self._chats.get_chat(farmer_id, chat_id)
            if chat is None:
                raise ApplicationError(code="CHAT_NOT_FOUND", status_code=404)
            resolved_chat_id = chat_id
        else:
            created = await self._chat_service.create_chat(farmer_id, ChatCreate())
            resolved_chat_id = created.id

        conversation_id = await self._provider.start_outbound_call(
            to_number=farmer.phone_number,
            custom_llm_extra_body={
                "farmer_id": str(farmer_id),
                "chat_id": str(resolved_chat_id),
            },
        )
        call = VoiceCallLog(
            farmer_id=farmer_id,
            chat_id=resolved_chat_id,
            direction="outbound",
            external_conversation_id=conversation_id,
            phone_number=farmer.phone_number,
            status="initiated",
        )
        self._calls.add(call)
        await self._calls.commit()
        logger.info(
            "voice_call.started",
            farmer_id=str(farmer_id),
            chat_id=str(resolved_chat_id),
            conversation_id=conversation_id,
        )
        return StartCallResponse(call_id=call.id, chat_id=resolved_chat_id, status=call.status)

    async def handle_post_call_webhook(self, *, raw_body: bytes, signature_header: str) -> None:
        event = self._provider.verify_post_call_webhook(
            raw_body=raw_body, signature_header=signature_header
        )
        event_type = event.get("type")
        data = event.get("data")
        if not isinstance(data, dict):
            return
        conversation_id = data.get("conversation_id")
        if not isinstance(conversation_id, str) or not conversation_id:
            return

        if event_type == "post_call_transcription":
            status = "completed" if data.get("status") == "done" else "failed"
            analysis = data.get("analysis")
            transcript_summary = (
                analysis.get("transcript_summary") if isinstance(analysis, dict) else None
            )
        elif event_type == "call_initiation_failure":
            status = "failed"
            transcript_summary = (
                data.get("failure_reason") if isinstance(data.get("failure_reason"), str) else None
            )
        else:
            return

        call = await self._calls.get_by_external_conversation_id(conversation_id)
        if call is None:
            # An inbound call we never proactively logged (see module docstring).
            call = VoiceCallLog(
                direction="inbound",
                external_conversation_id=conversation_id,
                status="initiated",
            )
            self._calls.add(call)
        await self._calls.mark_completed(
            call,
            status=status,
            transcript_summary=transcript_summary,
            ended_at=datetime.now(UTC),
        )
        await self._calls.commit()
        logger.info(
            "voice_call.ended",
            conversation_id=conversation_id,
            status=status,
            direction=call.direction,
        )

    async def generate_reply(
        self, *, extra_body: dict[str, object], messages: list[dict[str, object]]
    ) -> CustomLlmTurnResult:
        last_user_text = _last_user_message(messages)
        farmer_id = _parse_uuid(extra_body.get("farmer_id"))
        chat_id = _parse_uuid(extra_body.get("chat_id"))
        if farmer_id is None or chat_id is None or last_user_text is None:
            logger.info("voice_call.turn_unidentified")
            return CustomLlmTurnResult(reply_text=_FALLBACK_REPLY)

        farmer = await self._users.get_by_id(farmer_id)
        if farmer is None:
            logger.warning("voice_call.turn_farmer_not_found", farmer_id=str(farmer_id))
            return CustomLlmTurnResult(reply_text=_FALLBACK_REPLY)
        preferred_language = _parse_language(farmer.preferred_language)

        idempotency_key = hashlib.sha256(
            json.dumps(messages, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()
        result = await self._chat_service.send_message(
            farmer_id,
            chat_id,
            ChatMessageCreate(content=last_user_text),
            preferred_language=preferred_language,
            idempotency_key=idempotency_key,
        )
        return CustomLlmTurnResult(reply_text=result.assistant_message.content)


def _last_user_message(messages: list[dict[str, object]]) -> str | None:
    for message in reversed(messages):
        if message.get("role") == "user":
            content = message.get("content")
            if isinstance(content, str) and content.strip():
                return content.strip()
            return None
    return None


def _parse_uuid(value: object) -> UUID | None:
    if not isinstance(value, str):
        return None
    try:
        return UUID(value)
    except ValueError:
        return None


def _parse_language(value: str | None) -> SupportedLanguage | None:
    if not value:
        return None
    try:
        return SupportedLanguage(value)
    except ValueError:
        return None
