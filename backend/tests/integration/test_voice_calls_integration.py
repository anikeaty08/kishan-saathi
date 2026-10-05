"""End-to-end proof that one live phone-call turn really is two-way: an
HTTP request shaped exactly like ElevenLabs' Custom-LLM call reaches the
real Saathi Agent (:class:`ChatService`), the reply is persisted to the
farmer's actual chat history, and the response comes back as a valid
OpenAI-compatible SSE stream ElevenLabs can speak.
"""

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import Settings
from app.database.base import Base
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
