"""End-to-end proof that one live phone-call turn really is two-way: an
HTTP request shaped exactly like ElevenLabs' Custom-LLM call reaches the
real Saathi Agent (:class:`ChatService`), the reply is persisted to the
farmer's actual chat history, and the response comes back as a valid
OpenAI-compatible SSE stream ElevenLabs can speak.
"""

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import Settings
from app.core.errors import ApplicationError
from app.database.base import Base
from app.integrations.audio.openai_realtime import OpenAIRealtime, RealtimeConnection, RealtimeEvent
from app.integrations.llm.provider import (
    AssistantReply,
    ChatRiskClassification,
    ChatRiskReason,
    GeneratedTitle,
    LLMProvider,
    LLMRequest,
    LLMResult,
    LLMStreamResult,
    MemoryExtraction,
    MemoryExtractionRequest,
)
from app.main import create_app
from app.modules.chats.models import ChatMessage
from app.modules.chats.models import ChatSession as ChatSessionModel
from app.modules.users.models import FarmerProfile
from app.modules.voice.realtime_service import RealtimeVoiceService

FARMER = UUID("00000000-0000-0000-0000-000000000001")
CHAT = UUID("00000000-0000-0000-0000-000000000010")


class CapturingLLM(LLMProvider):
    def __init__(self) -> None:
        self.reply = AssistantReply(
            short_answer="Water tomatoes in the early morning, not in the evening."
        )

    async def respond(self, request: LLMRequest, *, model: str) -> LLMResult:
        del request
        return LLMResult(
            reply=self.reply, provider_response_id="resp-1", model=model, policy_reviewed=True
        )

    async def respond_stream(
        self, request: LLMRequest, *, model: str
    ) -> AsyncIterator[dict[str, object]]:
        del request
        yield {"event": "token", "data": self.reply.short_answer}
        yield {
            "event": "done",
            "result": LLMStreamResult(
                reply=self.reply, provider_response_id="resp-1", model=model, policy_reviewed=True
            ).model_dump(mode="json"),
        }

    async def close(self) -> None:
        return None

    async def extract_memories(
        self, request: MemoryExtractionRequest, *, model: str
    ) -> MemoryExtraction:
        del request, model
        return MemoryExtraction()

    async def generate_title(
        self, *, content: str, language: str, farmer_id: UUID, model: str
    ) -> GeneratedTitle:
        del content, language, farmer_id, model
        return GeneratedTitle(title="Watering schedule")

    async def classify_chat_risk(
        self, *, content: str, farmer_id: UUID, model: str
    ) -> ChatRiskClassification:
        del content, farmer_id, model
        return ChatRiskClassification(
            requires_primary_model=False,
            reason_code=ChatRiskReason.ROUTINE,
            is_agricultural=True,
        )


class SqliteDatabase:
    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession]) -> None:
        self._sessionmaker = sessionmaker

    async def ping(self) -> None:
        return None

    async def dispose(self) -> None:
        return None

    @asynccontextmanager
    async def session(self) -> AsyncIterator[AsyncSession]:
        async with self._sessionmaker() as session:
            yield session


def _sse_events(raw: bytes) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for line in raw.decode("utf-8").splitlines():
        if not line.startswith("data: "):
            continue
        payload = line.removeprefix("data: ")
        if payload == "[DONE]":
            continue
        events.append(json.loads(payload))
    return events


@pytest.mark.asyncio
async def test_custom_llm_turn_routes_through_the_real_saathi_agent_and_persists_it() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sessionmaker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async with sessionmaker() as setup_session:
        setup_session.add(
            FarmerProfile(
                id=FARMER,
                cognito_sub="voice-call-farmer",
                cognito_username="voice-call-farmer",
                email="farmer@example.test",
            )
        )
        setup_session.add(
            ChatSessionModel(
                id=CHAT, farmer_id=FARMER, scope_type="general", title="New conversation"
            )
        )
        await setup_session.commit()

    settings = Settings(
        _env_file=None,
        app_env="test",
        log_level="CRITICAL",
        database_url="postgresql+asyncpg://unused:unused@localhost:5432/unused",
        leaf_inference_backend="disabled",
        elevenlabs_inbound_shared_secret="shared-secret",
    )
    application = create_app(
        settings=settings,
        database=SqliteDatabase(sessionmaker),
        llm_provider=CapturingLLM(),
    )

    transport = ASGITransport(app=application, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/webhooks/elevenlabs/custom-llm",
            headers={"Authorization": "Bearer shared-secret"},
            json={
                "model": "saathi-agent",
                "messages": [
                    {"role": "system", "content": "You are speaking on a phone call."},
                    {"role": "user", "content": "When should I water my tomatoes?"},
                ],
                "stream": True,
                "elevenlabs_extra_body": {"farmer_id": str(FARMER), "chat_id": str(CHAT)},
            },
        )

    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/event-stream")
    events = _sse_events(response.content)
    assert len(events) == 2
    first, last = events
    assert first["object"] == "chat.completion.chunk"
    assert first["choices"][0]["delta"]["content"] == (
        "Water tomatoes in the early morning, not in the evening."
    )
    assert first["choices"][0]["finish_reason"] is None
    assert last["choices"][0]["finish_reason"] == "stop"
    assert response.content.rstrip(b"\n").endswith(b"data: [DONE]")

    async with sessionmaker() as verify_session:
        result = await verify_session.execute(
            select(ChatMessage).where(ChatMessage.chat_id == CHAT).order_by(ChatMessage.sequence)
        )
        messages = result.scalars().all()
    assert [m.role for m in messages] == ["user", "assistant"]
    assert messages[0].content == "When should I water my tomatoes?"
    assert messages[1].content == "Water tomatoes in the early morning, not in the evening."

    await engine.dispose()


class RealtimeTestConnection:
    def __init__(self) -> None:
        self.events: asyncio.Queue[RealtimeEvent] = asyncio.Queue()
        self.sent: asyncio.Queue[RealtimeEvent] = asyncio.Queue()

    async def __aiter__(self) -> AsyncIterator[RealtimeEvent]:
        while True:
            yield await self.events.get()

    async def send(self, event: RealtimeEvent) -> None:
        await self.sent.put(event)


class FakeRealtime(OpenAIRealtime):
    def __init__(self) -> None:
        self.connection = RealtimeTestConnection()
        self.calls = 0
        self.ended: list[str] = []
        self.fail_control = False

    async def create(self, offer: str, language: str) -> tuple[str, str]:
        assert "m=audio" in offer
        assert language == "kn"
        self.calls += 1
        return f"rtc_{self.calls}", "v=0\r\n"

    @asynccontextmanager
    async def attach(self, call_id: str) -> AsyncIterator[RealtimeConnection]:
        if self.fail_control:
            raise RuntimeError("Provider control unavailable")
        yield self.connection

    async def hang_up(self, call_id: str) -> None:
        self.ended.append(call_id)

    async def close(self) -> None:
        pass


@pytest.mark.asyncio
async def test_realtime_routes_turns_and_releases_the_owned_call(tmp_path: Path) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'realtime.sqlite'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    other_farmer = UUID(int=2)
    async with sessions() as db:
        db.add_all(
            [
                FarmerProfile(
                    id=FARMER,
                    cognito_sub="realtime-farmer",
                    cognito_username="realtime-farmer",
                    email="realtime@example.test",
                    preferred_language="kn",
                ),
                FarmerProfile(
                    id=other_farmer,
                    cognito_sub="other",
                    cognito_username="other",
                    email="other@example.test",
                ),
                ChatSessionModel(id=CHAT, farmer_id=FARMER, scope_type="general"),
            ]
        )
        await db.commit()

    provider = FakeRealtime()
    application = create_app(
        settings=Settings(
            _env_file=None,
            app_env="test",
            database_url="postgresql+asyncpg://unused:unused@localhost:5432/unused",
            leaf_inference_backend="disabled",
            realtime_voice_api_key=SecretStr("fake-key"),
            realtime_voice_pilot_farmers=frozenset({FARMER, other_farmer}),
        ),
        database=SqliteDatabase(sessions),
        llm_provider=CapturingLLM(),
        realtime_provider=provider,
    )
    service: RealtimeVoiceService = application.state.realtime_voice
    offer = "v=0\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\n"
    try:
        with pytest.raises(ApplicationError, match="CHAT_NOT_FOUND"):
            await service.start(other_farmer, CHAT, offer)
        assert provider.calls == 0
        provider.fail_control = True
        with pytest.raises(ApplicationError, match="REALTIME_VOICE_PROVIDER_FAILED"):
            await service.start(FARMER, CHAT, offer)
        assert provider.ended == ["rtc_1"]

        provider.fail_control = False
        call = await service.start(FARMER, CHAT, offer)
        with pytest.raises(ApplicationError, match="REALTIME_VOICE_ALREADY_ACTIVE"):
            await service.start(FARMER, CHAT, offer)
        with pytest.raises(ApplicationError, match="REALTIME_VOICE_CALL_ENDED"):
            await service.status(other_farmer, CHAT, call.call_id)
        await service.end(other_farmer, CHAT, call.call_id)
        assert provider.ended == ["rtc_1"]

        events = provider.connection.events
        await events.put({"type": "input_audio_buffer.speech_started", "item_id": "greeting"})
        await events.put(
            {
                "type": "conversation.item.input_audio_transcription.completed",
                "item_id": "greeting",
                "transcript": "ನಮಸ್ಕಾರ",
            }
        )
        native = await asyncio.wait_for(provider.connection.sent.get(), timeout=3)
        response = native["response"]
        assert isinstance(response, dict)
        assert response["input"] == [{"type": "item_reference", "id": "greeting"}]
        metadata = response["metadata"]
        greeting_id = "native_response"
        await events.put(
            {
                "type": "response.created",
                "response": {"id": greeting_id, "metadata": metadata},
            }
        )
        await events.put({"type": "output_audio_buffer.started", "response_id": greeting_id})
        await events.put(
            {
                "type": "response.output_audio_transcript.done",
                "response_id": greeting_id,
                "transcript": "Unplayed audio",
            }
        )
        await events.put({"type": "input_audio_buffer.speech_started", "item_id": "farm_question"})
        question: RealtimeEvent = {
            "type": "conversation.item.input_audio_transcription.completed",
            "item_id": "farm_question",
            "transcript": "When should I water my tomatoes?",
        }
        await events.put(question)
        await events.put(question)
        async with asyncio.timeout(4):
            while True:
                state = await service.status(FARMER, CHAT, call.call_id)
                if state.review_message_id is not None:
                    break
                await asyncio.sleep(0.025)
        assert state.input_item_id == "farm_question"
        assert provider.connection.sent.empty()

        async with sessions() as db:
            result = await db.scalars(
                select(ChatMessage)
                .where(ChatMessage.chat_id == CHAT)
                .order_by(ChatMessage.sequence)
            )
            messages = list(result)
        assert [message.role for message in messages] == ["user", "assistant", "user", "assistant"]
        assert [message.content for message in messages[:3]] == [
            "ನಮಸ್ಕಾರ",
            "ಧ್ವನಿ ಉತ್ತರ ಮಧ್ಯದಲ್ಲೇ ನಿಂತಿತು.",
            "When should I water my tomatoes?",
        ]
        assert messages[-1].id == state.review_message_id
        await service.end(FARMER, CHAT, call.call_id)
        assert provider.ended == ["rtc_1", "rtc_2"]
    finally:
        await service.close()
        await engine.dispose()
