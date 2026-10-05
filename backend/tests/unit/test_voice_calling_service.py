"""Tests for the telephony orchestration service: trigger an outbound call,
reconcile a signed post-call webhook, and route one live conversational
turn through the same Saathi Agent used for text chat.
"""

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, cast
from uuid import UUID, uuid4

import pytest

from app.core.config import Settings
from app.core.errors import ApplicationError
from app.modules.chats.schemas import (
    ChatCreate,
    ChatMessageCreate,
    ChatMessageResponse,
    ChatResponse,
    ChatScope,
    SendMessageResponse,
)
from app.modules.users.models import FarmerProfile
from app.modules.users.repository import UserRepositoryPort
from app.modules.users.schemas import SupportedLanguage
from app.modules.voice.calls_models import VoiceCallLog
from app.modules.voice.calls_service import VoiceCallingService

FARMER = UUID("00000000-0000-0000-0000-000000000001")
CHAT = UUID("00000000-0000-0000-0000-000000000010")
_NOW = datetime(2026, 1, 1, tzinfo=UTC)


@dataclass(slots=True)
class FakeFarmer:
    id: UUID
    phone_number: str | None
    preferred_language: str | None = None


class FakeUsers:
    def __init__(self, farmer: FakeFarmer | None) -> None:
        self.farmer = farmer

    async def get_by_subject(self, subject: str) -> FarmerProfile | None:
        raise NotImplementedError

    async def get_by_id(self, farmer_id: UUID) -> FarmerProfile | None:
        if self.farmer is not None and self.farmer.id == farmer_id:
            return cast(FarmerProfile, self.farmer)
        return None

    async def get_by_phone_number(self, phone_number: str) -> FarmerProfile | None:
        raise NotImplementedError

    def add(self, identity: Any) -> FarmerProfile:
        raise NotImplementedError


class FakeChats:
    def __init__(self, *, owned_chat_id: UUID | None) -> None:
        self.owned_chat_id = owned_chat_id

    async def get_chat(self, farmer_id: UUID, chat_id: UUID) -> object | None:
        del farmer_id
        return object() if chat_id == self.owned_chat_id else None


@dataclass(slots=True)
class FakeProvider:
    conversation_id: str = "conv-1"
    seen_calls: list[dict[str, Any]] = field(default_factory=list)

    async def start_outbound_call(
        self, *, to_number: str, custom_llm_extra_body: dict[str, str]
    ) -> str:
        self.seen_calls.append({"to_number": to_number, "extra_body": custom_llm_extra_body})
        return self.conversation_id

    def verify_post_call_webhook(self, *, raw_body: bytes, signature_header: str) -> dict[str, Any]:
        del raw_body, signature_header
        raise NotImplementedError

    async def close(self) -> None:
        return None


class FakeCalls:
    def __init__(self) -> None:
        self.added: list[VoiceCallLog] = []
        self.by_conversation: dict[str, VoiceCallLog] = {}
        self.committed = False

    def add(self, call: VoiceCallLog) -> None:
        call.id = uuid4()
        self.added.append(call)
        self.by_conversation[call.external_conversation_id] = call

    async def get_by_external_conversation_id(self, external_conversation_id: str) -> Any:
        return self.by_conversation.get(external_conversation_id)

    async def mark_completed(
        self,
        call: Any,
        *,
        status: str,
        transcript_summary: str | None,
        ended_at: datetime,
    ) -> None:
        call.status = status
        call.transcript_summary = transcript_summary
        call.ended_at = ended_at

    async def commit(self) -> None:
        self.committed = True


class FakeChatService:
    def __init__(self) -> None:
        self.created_chat_id = UUID("00000000-0000-0000-0000-000000000099")
        self.sent: list[dict[str, Any]] = []
        self.reply_text = "Water in the morning, not the evening."

    async def create_chat(self, farmer_id: UUID, data: ChatCreate) -> ChatResponse:
        del farmer_id, data
        return ChatResponse(
            id=self.created_chat_id,
            scope_type=ChatScope.GENERAL,
            farm_id=None,
            plot_id=None,
            diagnosis_case_id=None,
            title="New conversation",
            archived_at=None,
            created_at=_NOW,
            updated_at=_NOW,
        )

    async def send_message(
        self,
        farmer_id: UUID,
        chat_id: UUID,
        data: ChatMessageCreate,
        *,
        preferred_language: SupportedLanguage | None,
        idempotency_key: str,
    ) -> SendMessageResponse:
        self.sent.append(
            {
                "farmer_id": farmer_id,
                "chat_id": chat_id,
                "content": data.content,
                "idempotency_key": idempotency_key,
                "preferred_language": preferred_language,
            }
        )
        return SendMessageResponse(
            user_message=ChatMessageResponse(
                id=uuid4(), sequence=1, role="user", content=data.content, created_at=_NOW
            ),
            assistant_message=ChatMessageResponse(
                id=uuid4(),
                sequence=2,
                role="assistant",
                content=self.reply_text,
                created_at=_NOW,
            ),
            follow_up_questions=[],
            reminder_proposal=None,
        )


def _settings() -> Settings:
    return Settings(_env_file=None)


@pytest.mark.asyncio
async def test_start_outbound_call_requires_a_registered_phone_number() -> None:
    service = VoiceCallingService(
        settings=_settings(),
        provider=cast(Any, FakeProvider()),
        calls=cast(Any, FakeCalls()),
        chats=cast(Any, FakeChats(owned_chat_id=None)),
        chat_service=cast(Any, FakeChatService()),
        users=cast(UserRepositoryPort, FakeUsers(FakeFarmer(id=FARMER, phone_number=None))),
    )

    with pytest.raises(ApplicationError) as raised:
        await service.start_outbound_call(FARMER, None)

    assert raised.value.code == "VOICE_CALL_PHONE_NUMBER_NOT_SET"


@pytest.mark.asyncio
async def test_start_outbound_call_creates_a_chat_when_none_given() -> None:
    provider = FakeProvider()
    calls = FakeCalls()
    chat_service = FakeChatService()
    service = VoiceCallingService(
        settings=_settings(),
        provider=cast(Any, provider),
        calls=cast(Any, calls),
        chats=cast(Any, FakeChats(owned_chat_id=None)),
        chat_service=cast(Any, chat_service),
        users=cast(
            UserRepositoryPort, FakeUsers(FakeFarmer(id=FARMER, phone_number="+919876543210"))
        ),
    )

    response = await service.start_outbound_call(FARMER, None)

    assert response.chat_id == chat_service.created_chat_id
    assert response.status == "initiated"
    assert provider.seen_calls[0]["to_number"] == "+919876543210"
    assert provider.seen_calls[0]["extra_body"] == {
        "farmer_id": str(FARMER),
        "chat_id": str(chat_service.created_chat_id),
    }
    assert calls.committed


@pytest.mark.asyncio
async def test_start_outbound_call_rejects_an_unowned_chat_id() -> None:
    service = VoiceCallingService(
        settings=_settings(),
        provider=cast(Any, FakeProvider()),
        calls=cast(Any, FakeCalls()),
        chats=cast(Any, FakeChats(owned_chat_id=None)),
        chat_service=cast(Any, FakeChatService()),
        users=cast(
            UserRepositoryPort, FakeUsers(FakeFarmer(id=FARMER, phone_number="+919876543210"))
        ),
    )

    with pytest.raises(ApplicationError) as raised:
        await service.start_outbound_call(FARMER, CHAT)

    assert raised.value.code == "CHAT_NOT_FOUND"


@pytest.mark.asyncio
async def test_generate_reply_routes_an_identified_turn_through_the_saathi_agent() -> None:
    chat_service = FakeChatService()
    service = VoiceCallingService(
        settings=_settings(),
        provider=cast(Any, FakeProvider()),
        calls=cast(Any, FakeCalls()),
        chats=cast(Any, FakeChats(owned_chat_id=None)),
        chat_service=cast(Any, chat_service),
        users=cast(
            UserRepositoryPort, FakeUsers(FakeFarmer(id=FARMER, phone_number="+919876543210"))
        ),
    )

    result = await service.generate_reply(
        extra_body={"farmer_id": str(FARMER), "chat_id": str(CHAT)},
        messages=[
            {"role": "system", "content": "be helpful"},
            {"role": "user", "content": "When should I water my tomatoes?"},
        ],
    )

    assert result.reply_text == chat_service.reply_text
    assert chat_service.sent[0]["farmer_id"] == FARMER
    assert chat_service.sent[0]["chat_id"] == CHAT
    assert chat_service.sent[0]["content"] == "When should I water my tomatoes?"


@pytest.mark.asyncio
async def test_generate_reply_falls_back_safely_when_the_call_cannot_be_identified() -> None:
    chat_service = FakeChatService()
    service = VoiceCallingService(
        settings=_settings(),
        provider=cast(Any, FakeProvider()),
        calls=cast(Any, FakeCalls()),
        chats=cast(Any, FakeChats(owned_chat_id=None)),
        chat_service=cast(Any, chat_service),
        users=cast(UserRepositoryPort, FakeUsers(None)),
    )

    result = await service.generate_reply(
        extra_body={},
        messages=[{"role": "user", "content": "Hello, who is this?"}],
    )

    assert "Kishan Saathi" in result.reply_text
    assert chat_service.sent == []


@pytest.mark.asyncio
async def test_generate_reply_falls_back_when_the_farmer_no_longer_exists() -> None:
    chat_service = FakeChatService()
    service = VoiceCallingService(
        settings=_settings(),
        provider=cast(Any, FakeProvider()),
        calls=cast(Any, FakeCalls()),
        chats=cast(Any, FakeChats(owned_chat_id=None)),
        chat_service=cast(Any, chat_service),
        users=cast(UserRepositoryPort, FakeUsers(None)),
    )

    result = await service.generate_reply(
        extra_body={"farmer_id": str(FARMER), "chat_id": str(CHAT)},
        messages=[{"role": "user", "content": "Hello?"}],
    )

    assert "Kishan Saathi" in result.reply_text
    assert chat_service.sent == []


@pytest.mark.asyncio
async def test_post_call_webhook_updates_the_matching_logged_call() -> None:
    calls = FakeCalls()
    existing = VoiceCallLog(
        farmer_id=FARMER,
        chat_id=CHAT,
        direction="outbound",
        external_conversation_id="conv-1",
        phone_number="+919876543210",
        status="initiated",
    )
    calls.add(existing)

    class VerifyingProvider(FakeProvider):
        def verify_post_call_webhook(
            self, *, raw_body: bytes, signature_header: str
        ) -> dict[str, Any]:
            del raw_body, signature_header
            return {
                "type": "post_call_transcription",
                "data": {
                    "conversation_id": "conv-1",
                    "status": "done",
                    "analysis": {"transcript_summary": "Discussed irrigation timing."},
                },
            }

    service = VoiceCallingService(
        settings=_settings(),
        provider=cast(Any, VerifyingProvider()),
        calls=cast(Any, calls),
        chats=cast(Any, FakeChats(owned_chat_id=None)),
        chat_service=cast(Any, FakeChatService()),
        users=cast(UserRepositoryPort, FakeUsers(None)),
    )

    await service.handle_post_call_webhook(raw_body=b"{}", signature_header="t=1,v0=x")

    assert existing.status == "completed"
    assert existing.transcript_summary == "Discussed irrigation timing."
    assert existing.ended_at is not None
    assert calls.committed


@pytest.mark.asyncio
async def test_post_call_webhook_logs_a_previously_unknown_inbound_conversation() -> None:
    calls = FakeCalls()

    class VerifyingProvider(FakeProvider):
        def verify_post_call_webhook(
            self, *, raw_body: bytes, signature_header: str
        ) -> dict[str, Any]:
            del raw_body, signature_header
            return {
                "type": "post_call_transcription",
                "data": {"conversation_id": "conv-inbound", "status": "done"},
            }

    service = VoiceCallingService(
        settings=_settings(),
        provider=cast(Any, VerifyingProvider()),
        calls=cast(Any, calls),
        chats=cast(Any, FakeChats(owned_chat_id=None)),
        chat_service=cast(Any, FakeChatService()),
        users=cast(UserRepositoryPort, FakeUsers(None)),
    )

    await service.handle_post_call_webhook(raw_body=b"{}", signature_header="t=1,v0=x")

    logged = calls.by_conversation["conv-inbound"]
    assert logged.direction == "inbound"
    assert logged.status == "completed"
