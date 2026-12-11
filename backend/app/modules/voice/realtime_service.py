"""Lifecycle and turn routing for the allowlisted in-app voice pilot."""

import asyncio
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID, uuid4, uuid5

import structlog
from pydantic import BaseModel, Field
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.errors import ApplicationError
from app.core.rate_limits import PaidOperationRateLimiter
from app.database.session import DatabasePort
from app.integrations.audio.openai_realtime import OpenAIRealtime, RealtimeConnection, RealtimeEvent
from app.modules.chats.repository import ChatRepository
from app.modules.chats.schemas import ChatMessageCreate
from app.modules.chats.service import ChatService
from app.modules.users.repository import SqlAlchemyUserRepository
from app.modules.users.schemas import SupportedLanguage
from app.modules.voice.realtime_model import RealtimeVoiceLease

logger = structlog.get_logger(__name__)
CALL_DURATION = timedelta(minutes=10)
_INTERRUPTED = {
    "hi": "वॉइस जवाब बीच में रुक गया।",
    "kn": "ಧ್ವನಿ ಉತ್ತರ ಮಧ್ಯದಲ್ಲೇ ನಿಂತಿತು.",
    "ta": "குரல் பதில் இடையில் நிறுத்தப்பட்டது.",
}
_SOCIAL_TURNS = frozenset(
    {
        "hi",
        "hello",
        "hey",
        "namaste",
        "how are you",
        "thanks",
        "thank you",
        "नमस्ते",
        "नमस्कार",
        "आप कैसे हैं",
        "धन्यवाद",
        "शुक्रिया",
        "ನಮಸ್ಕಾರ",
        "ನಮಸ್ತೆ",
        "ಹೇಗಿದ್ದೀರಾ",
        "ಧನ್ಯವಾದಗಳು",
        "வணக்கம்",
        "நன்றி",
        "எப்படி இருக்கிறீர்கள்",
    }
)
_LANGUAGE_NAMES = {"hi": "Hindi", "kn": "Kannada", "ta": "Tamil", "en": "English"}


class RealtimeOffer(BaseModel):
    sdp: str = Field(min_length=32, max_length=24_000, pattern=r"^v=0")


class RealtimeAnswer(BaseModel):
    call_id: UUID
    sdp: str
    expires_at: datetime


class RealtimeStatus(BaseModel):
    input_item_id: str | None
    review_message_id: UUID | None
    turn_failed: bool


@dataclass(frozen=True)
class Call:
    farmer_id: UUID
    chat_id: UUID
    id: UUID
    expires_at: datetime
    language: SupportedLanguage
    provider_id: str


@dataclass
class NativeReply:
    token: str
    response_id: str | None = None
    caption: str | None = None
    started: bool = False


@dataclass
class TurnState:
    item_id: str | None = None
    seen: set[str] = field(default_factory=set)
    task: asyncio.Task[None] | None = None
    native: NativeReply | None = None


def is_direct_turn(text: str) -> bool:
    return " ".join(text.casefold().split()).strip(" .!?।,") in _SOCIAL_TURNS


def _field(event: RealtimeEvent, name: str, limit: int = 128) -> str | None:
    value = event.get(name)
    return value if isinstance(value, str) and 0 < len(value) <= limit else None


class RealtimeVoiceService:
    def __init__(
        self,
        settings: Settings,
        database: DatabasePort,
        provider: OpenAIRealtime,
        chat_service: Callable[[AsyncSession], ChatService],
        limiter: PaidOperationRateLimiter,
    ) -> None:
        self._settings = settings
        self._database = database
        self._provider = provider
        self._chat_service = chat_service
        self._limiter = limiter
        self._tasks: dict[UUID, asyncio.Task[None]] = {}
        self._reaper: asyncio.Task[None] | None = None

    def enabled(self, farmer_id: UUID) -> bool:
        invited = self._settings.realtime_voice_all_farmers or (
            farmer_id in self._settings.realtime_voice_pilot_farmers
        )
        return invited and bool(self._settings.realtime_voice_api_key.get_secret_value().strip())

    async def start(self, farmer_id: UUID, chat_id: UUID, offer: str) -> RealtimeAnswer:
        if not self.enabled(farmer_id):
            raise ApplicationError(code="REALTIME_VOICE_UNAVAILABLE", status_code=404)
        has_audio = any(line.startswith("m=audio ") for line in offer.splitlines())
        has_video = any(line.startswith("m=video ") for line in offer.splitlines())
        if not has_audio or has_video:
            logger.warning("voice.invalid_offer_media", has_audio=has_audio, has_video=has_video)
            raise ApplicationError(code="REALTIME_VOICE_SDP_INVALID", status_code=422)
        call_id = uuid4()
        expires_at = datetime.now(UTC) + CALL_DURATION
        async with self._database.session() as session:
            chat = await ChatRepository(session).get_chat(farmer_id, chat_id)
            if chat is None:
                raise ApplicationError(code="CHAT_NOT_FOUND", status_code=404)
            if chat.archived_at is not None:
                raise ApplicationError(code="CHAT_ARCHIVED", status_code=409)
            farmer = await SqlAlchemyUserRepository(session).get_by_id(farmer_id)
            if farmer is None:
                raise ApplicationError(code="CHAT_NOT_FOUND", status_code=404)
            try:
                language = SupportedLanguage(farmer.preferred_language or "en")
            except ValueError:
                language = SupportedLanguage.ENGLISH
            session.add(
                RealtimeVoiceLease(
                    farmer_id=farmer_id, chat_id=chat_id, call_id=call_id, expires_at=expires_at
                )
            )
            try:
                await session.commit()
            except IntegrityError as exc:
                raise ApplicationError(
                    code="REALTIME_VOICE_ALREADY_ACTIVE", status_code=409
                ) from exc

        provider_id: str | None = None
        task: asyncio.Task[None] | None = None
        ready: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        try:
            async with self._limiter.request(farmer_id, "transcription"):
                provider_id, sdp = await self._provider.create(offer, language.value)
            if not await self._update(call_id, provider_id=provider_id):
                raise RuntimeError("Call lease disappeared")
            call = Call(farmer_id, chat_id, call_id, expires_at, language, provider_id)
            task = asyncio.create_task(self._run(call, ready))
            self._tasks[call_id] = task
            await asyncio.wait_for(ready, timeout=6)
            return RealtimeAnswer(call_id=call_id, sdp=sdp, expires_at=expires_at)
        except BaseException as exc:
            if task is not None:
                if not task.done() and (not ready.done() or ready.cancelled()):
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            elif provider_id is None or await self._hang_up(provider_id):
                await self._delete(call_id)
            if isinstance(exc, ApplicationError) or not isinstance(exc, Exception):
                raise
            logger.warning("voice.realtime_setup_failed", error_type=type(exc).__name__)
            raise ApplicationError(code="REALTIME_VOICE_PROVIDER_FAILED", status_code=503) from exc

    async def status(self, farmer_id: UUID, chat_id: UUID, call_id: UUID) -> RealtimeStatus:
        async with self._database.session() as session:
            lease = await session.scalar(
                select(RealtimeVoiceLease).where(
                    RealtimeVoiceLease.farmer_id == farmer_id,
                    RealtimeVoiceLease.chat_id == chat_id,
                    RealtimeVoiceLease.call_id == call_id,
                    RealtimeVoiceLease.expires_at > datetime.now(UTC),
                )
            )
            if not self.enabled(farmer_id) or lease is None:
                raise ApplicationError(code="REALTIME_VOICE_CALL_ENDED", status_code=404)
            return RealtimeStatus(
                input_item_id=lease.input_item_id,
                review_message_id=lease.review_message_id,
                turn_failed=lease.turn_failed,
            )

    async def end(self, farmer_id: UUID, chat_id: UUID, call_id: UUID) -> None:
        async with self._database.session() as session:
            provider_id = await session.scalar(
                select(RealtimeVoiceLease.provider_id).where(
                    RealtimeVoiceLease.farmer_id == farmer_id,
                    RealtimeVoiceLease.chat_id == chat_id,
                    RealtimeVoiceLease.call_id == call_id,
                )
            )
        if provider_id is None:
            return
        task = self._tasks.get(call_id)
        if task is not None and not task.done():
            if not task.cancelling():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        elif await self._hang_up(provider_id):
            await self._delete(call_id)

    def start_reaper(self) -> None:
        if self._settings.realtime_voice_pilot_farmers:
            self._reaper = asyncio.create_task(self._reap_expired())

    async def close(self) -> None:
        tasks = list(self._tasks.values())
        if self._reaper is not None:
            tasks.append(self._reaper)
        for task in tasks:
            if not task.cancelling():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self._provider.close()

    async def _reap_expired(self) -> None:
        while True:
            try:
                async with self._database.session() as session:
                    expired = (
                        await session.execute(
                            select(RealtimeVoiceLease.call_id, RealtimeVoiceLease.provider_id)
                            .where(RealtimeVoiceLease.expires_at <= datetime.now(UTC))
                            .limit(50)
                        )
                    ).all()
                for call_id, provider_id in expired:
                    if provider_id is None or await self._hang_up(provider_id):
                        await self._delete(call_id)
            except Exception as exc:
                logger.warning("voice.realtime_reap_failed", error_type=type(exc).__name__)
            await asyncio.sleep(15)

    async def _hang_up(self, provider_id: str) -> bool:
        try:
            await self._provider.hang_up(provider_id)
        except Exception as exc:
            logger.warning("voice.realtime_hangup_failed", error_type=type(exc).__name__)
            return False
        return True

    async def _delete(self, call_id: UUID) -> None:
        async with self._database.session() as session:
            await session.execute(
                delete(RealtimeVoiceLease).where(RealtimeVoiceLease.call_id == call_id)
            )
            await session.commit()

    async def _update(self, call_id: UUID, **fields: object) -> bool:
        async with self._database.session() as session:
            changed = await session.scalar(
                update(RealtimeVoiceLease)
                .where(
                    RealtimeVoiceLease.call_id == call_id,
                    RealtimeVoiceLease.expires_at > datetime.now(UTC),
                )
                .values(**fields)
                .returning(RealtimeVoiceLease.call_id)
            )
            await session.commit()
            return changed is not None

    async def _run(self, call: Call, ready: asyncio.Future[None]) -> None:
        state = TurnState()
        try:
            async with asyncio.timeout_at(
                asyncio.get_running_loop().time()
                + (call.expires_at - datetime.now(UTC)).total_seconds()
            ):
                async with self._provider.attach(call.provider_id) as connection:
                    if not ready.done():
                        ready.set_result(None)
                    async for event in connection:
                        await self._on_event(call, connection, state, event)
        except TimeoutError:
            logger.info("voice.realtime_expired")
        except Exception as exc:
            logger.warning("voice.realtime_session_failed", error_type=type(exc).__name__)
        finally:
            if not ready.done():
                ready.set_exception(RuntimeError("Realtime control connection failed"))
            try:
                await self._cancel_turn(state)
            except Exception as exc:
                logger.warning("voice.realtime_turn_cleanup_failed", error_type=type(exc).__name__)
            finally:
                try:
                    if await self._hang_up(call.provider_id):
                        await self._delete(call.id)
                finally:
                    self._tasks.pop(call.id, None)

    async def _on_event(
        self, call: Call, connection: RealtimeConnection, state: TurnState, event: RealtimeEvent
    ) -> None:
        kind = event.get("type")
        item_id = _field(event, "item_id")
        if kind == "input_audio_buffer.speech_started":
            await self._cancel_turn(state)
            if state.native is not None:
                await self._stop_native(call, state)
            state.item_id = item_id
            if not await self._update(
                call.id, input_item_id=item_id, review_message_id=None, turn_failed=False
            ):
                raise RuntimeError("Call lease expired")
        elif kind == "conversation.item.input_audio_transcription.completed":
            transcript = _field(event, "transcript", limit=6000)
            if item_id is None or item_id in state.seen:
                return
            if transcript and transcript.strip():
                state.seen.add(item_id)
                if item_id == state.item_id:
                    state.task = asyncio.create_task(
                        self._answer(call, connection, state, item_id, transcript.strip())
                    )
                else:
                    await self._record(call, "user", item_id, transcript.strip())
            elif item_id == state.item_id:
                await self._update(call.id, turn_failed=True)
        elif (
            kind == "conversation.item.input_audio_transcription.failed"
            and item_id == state.item_id
        ):
            await self._update(call.id, turn_failed=True)
        elif state.native is not None:
            await self._native_event(call, state, event)

    async def _answer(
        self, call: Call, connection: RealtimeConnection, state: TurnState, item: str, text: str
    ) -> None:
        try:
            user_message_id = await self._record(call, "user", item, text)
            if is_direct_turn(text):
                token = uuid4().hex
                language = _LANGUAGE_NAMES.get(call.language.value, call.language.name.title())
                state.native = NativeReply(token)
                await connection.send(
                    {
                        "type": "response.create",
                        "response": {
                            "conversation": "auto",
                            "input": [{"type": "item_reference", "id": item}],
                            "output_modalities": ["audio"],
                            "metadata": {"saathi_turn": token},
                            "max_output_tokens": 128,
                            "instructions": (
                                f"You are Saathi. In {language}, reply in one quick sentence "
                                f"to this greeting or thanks: {text!r}. "
                                "Only greet the caller or acknowledge their thanks. Give no advice."
                            ),
                        },
                    }
                )
                return
            async with (
                self._limiter.request(call.farmer_id, "chat"),
                self._database.session() as db,
            ):
                result = await self._chat_service(db).send_message(
                    call.farmer_id,
                    call.chat_id,
                    ChatMessageCreate(content=text),
                    preferred_language=call.language,
                    idempotency_key=f"realtime-{user_message_id}",
                    voice_user_message_id=user_message_id,
                )
            if state.item_id == item:
                await self._update(call.id, review_message_id=result.assistant_message.id)
        except Exception as exc:
            logger.warning("voice.realtime_turn_failed", error_type=type(exc).__name__)
            if state.item_id == item:
                await self._update(call.id, turn_failed=True)

    async def _native_event(self, call: Call, state: TurnState, event: RealtimeEvent) -> None:
        native = state.native
        assert native is not None
        kind = event.get("type")
        response = event.get("response")
        if kind in {"response.created", "response.done"} and isinstance(response, dict):
            metadata = response.get("metadata")
            if isinstance(metadata, dict) and metadata.get("saathi_turn") == native.token:
                native.response_id = _field(response, "id")
                if kind == "response.done" and response.get("status") != "completed":
                    if native.started:
                        await self._record_interruption(call, native)
                    state.native = None
                    if response.get("status") != "cancelled":
                        await self._update(call.id, turn_failed=True)
        elif native.response_id is not None and event.get("response_id") == native.response_id:
            if kind == "output_audio_buffer.started":
                native.started = True
            elif kind == "response.output_audio_transcript.done":
                native.caption = _field(event, "transcript", limit=6000)
            elif kind == "output_audio_buffer.stopped":
                state.native = None
                if native.caption and native.caption.strip():
                    await self._record(call, "assistant", native.token, native.caption.strip())
            elif kind == "output_audio_buffer.cleared":
                state.native = None
                if native.started:
                    await self._record_interruption(call, native)
        elif kind == "error" and native.response_id is None:
            state.native = None
            await self._update(call.id, turn_failed=True)

    async def _stop_native(self, call: Call, state: TurnState) -> None:
        native = state.native
        state.native = None
        if native is not None and native.started:
            await self._record_interruption(call, native)
        # VAD cancels the default-conversation response and clears WebRTC playback.

    async def _record_interruption(self, call: Call, native: NativeReply) -> None:
        await self._record(
            call,
            "assistant",
            native.token,
            _INTERRUPTED.get(call.language.value, "Voice reply interrupted."),
        )

    async def _record(
        self, call: Call, role: Literal["user", "assistant"], item: str, text: str
    ) -> UUID:
        message_id = uuid5(call.id, f"{role}:{item}")
        async with self._database.session() as session:
            await self._chat_service(session).record_voice_message(
                call.farmer_id, call.chat_id, message_id=message_id, role=role, content=text
            )
        return message_id

    @staticmethod
    async def _cancel_turn(state: TurnState) -> None:
        pending = state.task
        state.task = None
        if pending is not None:
            if not pending.done():
                pending.cancel()
            with suppress(asyncio.CancelledError):
                await pending
