"""Scoped chat lifecycle, context selection, and LLM coordination."""

import asyncio
import hashlib
import json
import re
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID

import structlog

from app.core.errors import ApplicationError
from app.integrations.llm.provider import (
    AssistantReply,
    ChatRiskReason,
    LLMRequest,
    LLMStreamResult,
    LLMTask,
    LLMTool,
    ReminderProposalDraft,
    ReplyDisposition,
)
from app.integrations.llm.router import LLMRouter
from app.integrations.memory.provider import (
    MemoryProvider,
    MemoryScope,
    MemoryScopeType,
)
from app.integrations.search.provider import UnavailableWebSearchProvider, WebSearchProvider
from app.modules.chats.models import ChatMessage, ChatSendOperation, ChatSession
from app.modules.chats.ports import PlotWeatherPort
from app.modules.chats.prompts import (
    PromptContext,
    PromptContextEntry,
    build_input_envelope,
    build_instructions,
    render_reply,
    render_treatment,
)
from app.modules.chats.repository import ChatRepository
from app.modules.chats.schemas import (
    ChatCreate,
    ChatDetailResponse,
    ChatMessageCreate,
    ChatMessagePage,
    ChatMessageResponse,
    ChatResponse,
    ChatUpdate,
    SendMessageResponse,
)
from app.modules.diagnoses.repository import DiagnosisRepository
from app.modules.farms.repository import FarmRepository
from app.modules.memories.repository import MemoryRepository
from app.modules.memories.writer import ScopedMemoryWriter
from app.modules.reminders.models import ReminderProposal
from app.modules.reminders.repository import ReminderRepository
from app.modules.reminders.schemas import ProposalResponse
from app.modules.users.schemas import SupportedLanguage

logger = structlog.get_logger(__name__)

__all__ = ["ChatService", "PromptContext", "PromptContextEntry"]

_STREAM_PIECE_WORDS = 3
_STREAM_PIECE_DELAY_SECONDS = 0.02


def _stream_pieces(content: str) -> list[str]:
    """Split validated reply text into a few whitespace-preserving words per piece.

    Joining the pieces always reproduces ``content`` exactly, so a client that appends
    every delta renders the same text that is persisted.
    """

    tokens = re.findall(r"\s+|\S+", content)
    pieces: list[str] = []
    current: list[str] = []
    words = 0
    for token in tokens:
        current.append(token)
        if not token.isspace():
            words += 1
        if words >= _STREAM_PIECE_WORDS:
            pieces.append("".join(current))
            current, words = [], 0
    if current:
        pieces.append("".join(current))
    return pieces


class ChatService:
    """Keep persisted sessions isolated and send only bounded relevant context."""

    def __init__(
        self,
        *,
        repository: ChatRepository,
        farms: FarmRepository,
        diagnoses: DiagnosisRepository,
        memory: MemoryProvider,
        llm: LLMRouter,
        plot_weather: PlotWeatherPort,
        reminders: ReminderRepository,
        canonical_memory: MemoryRepository,
        memory_writer: ScopedMemoryWriter,
        web_search: WebSearchProvider,
    ) -> None:
        self._repository = repository
        self._farms = farms
        self._diagnoses = diagnoses
        self._memory = memory
        self._llm = llm
        self._plot_weather = plot_weather
        self._reminders = reminders
        self._canonical_memory = canonical_memory
        self._memory_writer = memory_writer
        self._web_search = web_search

    async def create_chat(self, farmer_id: UUID, data: ChatCreate) -> ChatResponse:
        farm_id, plot_id, case_id = await self._validate_scope(farmer_id, data)
        chat = ChatSession(
            farmer_id=farmer_id,
            scope_type=data.scope_type.value,
            farm_id=farm_id,
            plot_id=plot_id,
            diagnosis_case_id=case_id,
            title="New conversation",
        )
        self._repository.add(chat)
        await self._repository.commit()
        await self._repository.refresh(chat)
        return self._response(chat, (farm_id, plot_id))

    async def list_chats(
        self,
        farmer_id: UUID,
        *,
        include_archived: bool,
        scope_type: str | None = None,
        farm_id: UUID | None = None,
        plot_id: UUID | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[ChatResponse]:
        chats = await self._repository.list_chats(
            farmer_id,
            include_archived=include_archived,
            scope_type=scope_type,
            farm_id=farm_id,
            plot_id=plot_id,
            limit=limit,
            offset=offset,
        )
        scopes = await self._repository.effective_scope_ids(farmer_id, chats)
        latest = await self._repository.latest_messages(farmer_id, [chat.id for chat in chats])
        responses = []
        for chat in chats:
            response = self._response(chat, scopes[chat.id])
            if (message := latest.get(chat.id)) is not None:
                response = response.model_copy(
                    update={
                        "last_message_preview": " ".join(message.content.split())[:160],
                        "last_message_role": message.role,
                        "last_message_at": message.created_at,
                    }
                )
            responses.append(response)
        return responses

    async def get_chat(self, farmer_id: UUID, chat_id: UUID) -> ChatDetailResponse:
        chat = await self._chat(farmer_id, chat_id)
        messages = await self._repository.recent_messages(farmer_id, chat_id, limit=50)
        scopes = await self._repository.effective_scope_ids(farmer_id, [chat])
        return ChatDetailResponse(
            **self._response(chat, scopes[chat.id]).model_dump(),
            messages=[ChatMessageResponse.model_validate(item) for item in messages],
        )

    async def message_page(
        self,
        farmer_id: UUID,
        chat_id: UUID,
        *,
        limit: int,
        before_sequence: int | None,
    ) -> ChatMessagePage:
        await self._chat(farmer_id, chat_id)
        values = await self._repository.messages_page(
            farmer_id,
            chat_id,
            limit=limit + 1,
            before_sequence=before_sequence,
        )
        has_more = len(values) > limit
        page = values[-limit:] if has_more else values
        return ChatMessagePage(
            items=[ChatMessageResponse.model_validate(item) for item in page],
            next_before_sequence=page[0].sequence if has_more and page else None,
        )

    async def update_chat(self, farmer_id: UUID, chat_id: UUID, data: ChatUpdate) -> ChatResponse:
        chat = await self._chat(farmer_id, chat_id, for_update=True)
        if "title" in data.model_fields_set:
            chat.title = data.title or chat.title
        if "archived" in data.model_fields_set:
            chat.archived_at = datetime.now(tz=UTC) if data.archived else None
        await self._repository.commit()
        await self._repository.refresh(chat)
        scopes = await self._repository.effective_scope_ids(farmer_id, [chat])
        return self._response(chat, scopes[chat.id])

    async def delete_chat(self, farmer_id: UUID, chat_id: UUID) -> None:
        await self._repository.delete(await self._chat(farmer_id, chat_id))
        await self._repository.commit()

    async def send_message(
        self,
        farmer_id: UUID,
        chat_id: UUID,
        data: ChatMessageCreate,
        *,
        preferred_language: SupportedLanguage | None,
        idempotency_key: str,
        voice_user_message_id: UUID | None = None,
    ) -> SendMessageResponse:
        # Read context without holding a database lock across provider latency.
        chat = await self._chat(farmer_id, chat_id)
        request_hash = hashlib.sha256(data.content.encode()).hexdigest()
        previous = await self._repository.get_send_operation(farmer_id, chat_id, idempotency_key)
        if previous is not None:
            if previous.request_hash != request_hash:
                raise ApplicationError(code="IDEMPOTENCY_KEY_REUSED", status_code=409)
            return SendMessageResponse.model_validate(previous.response)
        if chat.archived_at is not None:
            raise ApplicationError(code="CHAT_ARCHIVED", status_code=409)
        farm_id, plot_id = await self._effective_scope(farmer_id, chat)
        recent = await self._repository.recent_messages(farmer_id, chat_id, limit=10)
        if voice_user_message_id is not None:
            recent = [message for message in recent if message.id != voice_user_message_id]
        context = await self._context(
            farmer_id,
            chat,
            data.content,
            farm_id=farm_id,
            plot_id=plot_id,
        )
        # Release the read transaction and its pooled connection before any
        # model call. Final persistence is serialized in a short locked section.
        await self._repository.commit()
        task, is_agricultural, risk_reason = await self._task_for_message(
            farmer_id,
            chat,
            data.content,
            farm_id=farm_id,
            plot_id=plot_id,
            recent=recent,
            context=context,
        )
        tools = self._tools(farmer_id, plot_id) if is_agricultural else ()
        allow_diagnosis = self._has_classifier_authority(context)
        allow_specific_treatment = await self._prepare_treatment_context(
            farmer_id,
            chat,
            plot_id,
            context,
            risk_reason=risk_reason,
        )
        generated_title = (
            self._local_title(data.content) if chat.title == "New conversation" else None
        )
        try:
            result = await self._llm.respond(
                LLMRequest(
                    task=task,
                    instructions=self._instructions(
                        preferred_language,
                        force_out_of_scope=not is_agricultural,
                        allow_diagnosis=allow_diagnosis,
                        allow_specific_treatment=allow_specific_treatment,
                    ),
                    input_text=self._input(
                        recent,
                        context,
                        data.content,
                        scope_gate=("in_scope" if is_agricultural else "out_of_scope"),
                    ),
                    farmer_id=farmer_id,
                    tools=tools,
                    allow_diagnosis=allow_diagnosis,
                    allow_specific_treatment=allow_specific_treatment,
                    required_disposition=(
                        ReplyDisposition.IN_SCOPE
                        if is_agricultural
                        else ReplyDisposition.OUT_OF_SCOPE
                    ),
                )
            )
            if not result.policy_reviewed:
                raise ApplicationError(code="LLM_POLICY_REVIEW_REQUIRED", status_code=502)
            expected_disposition = (
                ReplyDisposition.IN_SCOPE if is_agricultural else ReplyDisposition.OUT_OF_SCOPE
            )
            reply = result.reply
            if reply.disposition != expected_disposition:
                raise ApplicationError(code="LLM_SCOPE_POLICY_VIOLATION", status_code=422)
            if not allow_diagnosis and any(
                evidence.source.value == "trained_leaf_classifier"
                for evidence in reply.evidence_used
            ):
                raise ApplicationError(code="LLM_DIAGNOSIS_POLICY_VIOLATION", status_code=422)
            reply = self._validate_diagnosis_discussion(
                reply,
                context,
                allow_diagnosis=allow_diagnosis,
            )
            self._validate_treatment_policy(
                reply,
                allow_specific_treatment=allow_specific_treatment,
            )
            content = render_reply(reply)
            if reply.treatment is not None:
                content = f"{content}\n\n{render_treatment(reply.treatment)}"
            # Reacquire and lock only for the atomic sequence allocation and
            # persistence. A concurrent completed retry wins by idempotency key.
            locked_chat = await self._chat(farmer_id, chat_id, for_update=True)
            if voice_user_message_id is not None and locked_chat.archived_at is not None:
                raise ApplicationError(code="CHAT_ARCHIVED", status_code=409)
            previous = await self._repository.get_send_operation(
                farmer_id, chat_id, idempotency_key
            )
            if previous is not None:
                if previous.request_hash != request_hash:
                    raise ApplicationError(code="IDEMPOTENCY_KEY_REUSED", status_code=409)
                await self._repository.rollback()
                return SendMessageResponse.model_validate(previous.response)
            sequence = await self._repository.next_sequence(farmer_id, chat_id)
            if voice_user_message_id is None:
                user_message = ChatMessage(
                    farmer_id=farmer_id,
                    chat_id=chat_id,
                    sequence=sequence,
                    role="user",
                    content=data.content,
                )
                self._repository.add(user_message)
                sequence += 1
            else:
                saved = await self._repository.message(farmer_id, chat_id, voice_user_message_id)
                if saved is None or saved.role != "user" or saved.content != data.content:
                    raise ApplicationError(code="CHAT_MESSAGE_NOT_FOUND", status_code=404)
                user_message = saved
            assistant_message = ChatMessage(
                farmer_id=farmer_id,
                chat_id=chat_id,
                sequence=sequence,
                role="assistant",
                content=content,
                model=result.model,
                provider_response_id=result.provider_response_id,
                structured_content=reply.model_dump(mode="json"),
            )
            self._repository.add(assistant_message)
            reminder_proposal = (
                self._pending_reminder(farmer_id, locked_chat, plot_id, reply.reminder_proposal)
                if voice_user_message_id is None
                else None
            )
            if reminder_proposal is not None:
                self._reminders.add(reminder_proposal)
            if locked_chat.title == "New conversation" and generated_title is not None:
                locked_chat.title = generated_title
            await self._repository.flush()
            await self._repository.refresh(user_message)
            await self._repository.refresh(assistant_message)
            if reminder_proposal is not None:
                await self._reminders.refresh(reminder_proposal)
            response = SendMessageResponse(
                user_message=ChatMessageResponse.model_validate(user_message),
                assistant_message=ChatMessageResponse.model_validate(assistant_message),
                follow_up_questions=reply.follow_up_questions,
                reminder_proposal=(
                    ProposalResponse.model_validate(reminder_proposal)
                    if reminder_proposal is not None
                    else None
                ),
            )
            self._repository.add(
                ChatSendOperation(
                    farmer_id=farmer_id,
                    chat_id=chat_id,
                    idempotency_key=idempotency_key,
                    request_hash=request_hash,
                    response=response.model_dump(mode="json"),
                )
            )
            if voice_user_message_id is None and (farm_id is not None or plot_id is not None):
                self._memory_writer.schedule_scoped_message(
                    farmer_id,
                    locked_chat.id,
                    user_message,
                    farm_id=farm_id if plot_id is None else None,
                    plot_id=plot_id,
                )
            await self._repository.commit()
        except Exception:
            await self._repository.rollback()
            raise
        return response

    async def record_voice_message(
        self,
        farmer_id: UUID,
        chat_id: UUID,
        *,
        message_id: UUID,
        role: Literal["user", "assistant"],
        content: str,
    ) -> None:
        """Append a provider-observed voice caption through the chat's sequence lock."""
        chat = await self._chat(farmer_id, chat_id, for_update=True)
        if chat.archived_at is not None:
            raise ApplicationError(code="CHAT_ARCHIVED", status_code=409)
        farm_id, plot_id = await self._effective_scope(farmer_id, chat)
        if await self._repository.message(farmer_id, chat_id, message_id) is not None:
            return
        message = ChatMessage(
            id=message_id,
            farmer_id=farmer_id,
            chat_id=chat_id,
            sequence=await self._repository.next_sequence(farmer_id, chat_id),
            role=role,
            content=content,
        )
        self._repository.add(message)
        chat.updated_at = datetime.now(UTC)
        if role == "user":
            if chat.title == "New conversation":
                chat.title = self._local_title(content)
            if farm_id is not None or plot_id is not None:
                self._memory_writer.schedule_scoped_message(
                    farmer_id, chat_id, message,
                    farm_id=farm_id if plot_id is None else None,
                    plot_id=plot_id,
                )
        await self._repository.commit()

    async def stream_message(
        self,
        farmer_id: UUID,
        chat_id: UUID,
        data: ChatMessageCreate,
        *,
        preferred_language: SupportedLanguage | None,
        idempotency_key: str,
    ) -> AsyncIterator[dict[str, Any]]:
        """Generate, render, and persist one turn on the request connection."""

        yield {"event": "status", "status": "Preparing context..."}
        chat = await self._chat(farmer_id, chat_id)
        request_hash = hashlib.sha256(data.content.encode()).hexdigest()
        previous = await self._repository.get_send_operation(farmer_id, chat_id, idempotency_key)
        if previous is not None:
            if previous.request_hash != request_hash:
                yield {"event": "error", "error_code": "IDEMPOTENCY_KEY_REUSED"}
                return
            yield {"event": "done", "result": previous.response}
            return
        if chat.archived_at is not None:
            yield {"event": "error", "error_code": "CHAT_ARCHIVED"}
            return

        farm_id, plot_id = await self._effective_scope(farmer_id, chat)
        recent = await self._repository.recent_messages(farmer_id, chat_id, limit=10)
        context = await self._context(
            farmer_id,
            chat,
            data.content,
            farm_id=farm_id,
            plot_id=plot_id,
        )
        await self._repository.commit()

        task, is_agricultural, risk_reason = await self._task_for_message(
            farmer_id,
            chat,
            data.content,
            farm_id=farm_id,
            plot_id=plot_id,
            recent=recent,
            context=context,
        )
        tools = self._tools(farmer_id, plot_id) if is_agricultural else ()
        allow_diagnosis = self._has_classifier_authority(context)
        allow_specific_treatment = await self._prepare_treatment_context(
            farmer_id,
            chat,
            plot_id,
            context,
            risk_reason=risk_reason,
        )
        expected_disposition = (
            ReplyDisposition.IN_SCOPE if is_agricultural else ReplyDisposition.OUT_OF_SCOPE
        )
        generated_title = (
            self._local_title(data.content) if chat.title == "New conversation" else None
        )

        try:
            request = LLMRequest(
                task=task,
                instructions=self._instructions(
                    preferred_language,
                    force_out_of_scope=not is_agricultural,
                    allow_diagnosis=allow_diagnosis,
                    allow_specific_treatment=allow_specific_treatment,
                ),
                input_text=self._input(
                    recent,
                    context,
                    data.content,
                    scope_gate=("in_scope" if is_agricultural else "out_of_scope"),
                ),
                farmer_id=farmer_id,
                tools=tools,
                allow_diagnosis=allow_diagnosis,
                allow_specific_treatment=allow_specific_treatment,
                required_disposition=expected_disposition,
            )

            final_result: LLMStreamResult | None = None
            async for chunk in self._llm.respond_stream(request):
                event = chunk.get("event")
                if event == "token":
                    # Provider text is held back: farmer-visible text streams only after the
                    # typed reply passes the diagnosis and treatment policy checks below.
                    continue
                if event == "done":
                    value = chunk.get("result")
                    final_result = LLMStreamResult.model_validate(value)
                elif event == "error":
                    yield chunk
                    return
                else:
                    yield chunk

            if final_result is None:
                yield {"event": "error", "error_code": "LLM_STREAM_FAILED"}
                return
            if not final_result.policy_reviewed:
                raise ApplicationError(code="LLM_POLICY_REVIEW_REQUIRED", status_code=502)
            reply = final_result.reply
            if reply.disposition != expected_disposition:
                raise ApplicationError(code="LLM_SCOPE_POLICY_VIOLATION", status_code=422)
            if not allow_diagnosis and any(
                evidence.source.value == "trained_leaf_classifier"
                for evidence in reply.evidence_used
            ):
                raise ApplicationError(code="LLM_DIAGNOSIS_POLICY_VIOLATION", status_code=422)
            reply = self._validate_diagnosis_discussion(
                reply,
                context,
                allow_diagnosis=allow_diagnosis,
            )
            self._validate_treatment_policy(
                reply,
                allow_specific_treatment=allow_specific_treatment,
            )
            content = render_reply(reply)
            if reply.treatment is not None:
                content = f"{content}\n\n{render_treatment(reply.treatment)}"
            for piece in _stream_pieces(content):
                yield {"event": "token", "data": piece}
                await asyncio.sleep(_STREAM_PIECE_DELAY_SECONDS)

            locked_chat = await self._chat(farmer_id, chat_id, for_update=True)
            previous = await self._repository.get_send_operation(
                farmer_id,
                chat_id,
                idempotency_key,
            )
            if previous is not None:
                if previous.request_hash != request_hash:
                    yield {"event": "error", "error_code": "IDEMPOTENCY_KEY_REUSED"}
                    await self._repository.rollback()
                    return
                await self._repository.rollback()
                yield {"event": "done", "result": previous.response}
                return

            sequence = await self._repository.next_sequence(farmer_id, chat_id)
            user_message = ChatMessage(
                farmer_id=farmer_id,
                chat_id=chat_id,
                sequence=sequence,
                role="user",
                content=data.content,
            )
            self._repository.add(user_message)
            assistant_message = ChatMessage(
                farmer_id=farmer_id,
                chat_id=chat_id,
                sequence=sequence + 1,
                role="assistant",
                content=content,
                model=final_result.model,
                provider_response_id=final_result.provider_response_id,
                structured_content=reply.model_dump(mode="json"),
            )
            self._repository.add(assistant_message)
            reminder_proposal = self._pending_reminder(
                farmer_id, locked_chat, plot_id, reply.reminder_proposal
            )
            if reminder_proposal is not None:
                self._reminders.add(reminder_proposal)
            if locked_chat.title == "New conversation" and generated_title is not None:
                locked_chat.title = generated_title

            await self._repository.flush()
            await self._repository.refresh(user_message)
            await self._repository.refresh(assistant_message)
            if reminder_proposal is not None:
                await self._reminders.refresh(reminder_proposal)

            response = SendMessageResponse(
                user_message=ChatMessageResponse.model_validate(user_message),
                assistant_message=ChatMessageResponse.model_validate(assistant_message),
                follow_up_questions=reply.follow_up_questions,
                reminder_proposal=(
                    ProposalResponse.model_validate(reminder_proposal)
                    if reminder_proposal is not None
                    else None
                ),
            )

            self._repository.add(
                ChatSendOperation(
                    farmer_id=farmer_id,
                    chat_id=chat_id,
                    idempotency_key=idempotency_key,
                    request_hash=request_hash,
                    response=response.model_dump(mode="json"),
                )
            )
            if farm_id is not None or plot_id is not None:
                self._memory_writer.schedule_scoped_message(
                    farmer_id,
                    locked_chat.id,
                    user_message,
                    farm_id=farm_id if plot_id is None else None,
                    plot_id=plot_id,
                )
            await self._repository.commit()

            yield {"event": "done", "result": response.model_dump(mode="json")}

        except ApplicationError as exc:
            await self._repository.rollback()
            yield {"event": "error", "error_code": exc.code}
        except (TypeError, ValueError):
            await self._repository.rollback()
            yield {"event": "error", "error_code": "LLM_INVALID_RESPONSE"}
        except Exception:
            await self._repository.rollback()
            yield {"event": "error", "error_code": "INTERNAL_SERVER_ERROR"}

    async def _task_for_message(
        self,
        farmer_id: UUID,
        chat: ChatSession,
        content: str,
        *,
        farm_id: UUID | None,
        plot_id: UUID | None,
        recent: list[ChatMessage],
        context: PromptContext,
    ) -> tuple[LLMTask, bool, ChatRiskReason]:
        if self._is_fast_routine_message(content):
            return LLMTask.ROUTINE_CHAT, True, ChatRiskReason.ROUTINE
        try:
            classification = await self._llm.classify_chat_risk(
                content=content,
                farmer_id=farmer_id,
            )
        except ApplicationError:
            return LLMTask.AGRICULTURAL_GUIDANCE, True, ChatRiskReason.UNCERTAIN
        task = (
            LLMTask.AGRICULTURAL_GUIDANCE
            if classification.requires_primary_model
            else LLMTask.ROUTINE_CHAT
        )
        return task, classification.is_agricultural, classification.reason_code

    async def _prepare_treatment_context(
        self,
        farmer_id: UUID,
        chat: ChatSession,
        plot_id: UUID | None,
        context: PromptContext,
        *,
        risk_reason: ChatRiskReason,
    ) -> bool:
        """Release specific treatment only for one fully grounded scan case."""

        has_active_assessment = any(
            item.kind == "active_classifier_assessment"
            and self._is_classifier_authority_entry(item)
            for item in context.verified_context
        )
        has_linked_crop_stage = any(
            item.kind == "diagnosis_linked_crop" and bool(item.data.get("stage"))
            for item in context.untrusted_context
        )
        if not all(
            (
                risk_reason is ChatRiskReason.TREATMENT_SAFETY,
                chat.diagnosis_case_id is not None,
                plot_id is not None,
                has_active_assessment,
                has_linked_crop_stage,
            )
        ):
            return False

        assert plot_id is not None
        try:
            current, forecast = await asyncio.gather(
                self._plot_weather.current(farmer_id, plot_id),
                self._plot_weather.forecast(farmer_id, plot_id),
            )
        except ApplicationError as exc:
            logger.info("chat.treatment_weather_unavailable", error_code=exc.code)
            return False
        if current.is_stale or forecast.is_stale:
            logger.info("chat.treatment_weather_stale")
            return False
        context.add_provider(
            "current_plot_weather",
            current.provider,
            response=current.model_dump(mode="json"),
        )
        context.add_provider(
            "plot_forecast",
            forecast.provider,
            response=forecast.model_dump(mode="json"),
        )
        return True

    @staticmethod
    def _is_fast_routine_message(content: str) -> bool:
        """Route unambiguous greetings locally to avoid a second model round trip."""

        normalized = " ".join(content.casefold().strip().split()).strip(".!?,")
        return normalized in {
            "hello",
            "hey",
            "hey sup",
            "hi",
            "hii",
            "hiii",
            "how are you",
            "namaste",
            "sup",
        }

    @staticmethod
    def _has_classifier_authority(context: PromptContext) -> bool:
        return any(
            ChatService._is_classifier_authority_entry(item) for item in context.verified_context
        )

    @staticmethod
    def _is_classifier_authority_entry(item: PromptContextEntry) -> bool:
        return (
            item.data.get("source") == "trained_leaf_classifier"
            and item.data.get("assessment_id") is not None
            and item.data.get("primary_disease") is not None
            and item.data.get("confidence_label") is not None
        )

    @staticmethod
    def _validate_diagnosis_discussion(
        reply: object,
        context: PromptContext,
        *,
        allow_diagnosis: bool,
    ) -> AssistantReply:
        from app.integrations.llm.provider import AssistantReply
        from app.integrations.llm.safety import reject_ungrounded_diagnosis

        value = AssistantReply.model_validate(reply)
        discussion = value.diagnosis_discussion
        if not allow_diagnosis:
            if discussion is not None:
                raise ApplicationError(code="LLM_DIAGNOSIS_POLICY_VIOLATION", status_code=422)
            try:
                reject_ungrounded_diagnosis(value.short_answer)
            except ValueError as exc:
                logger.warning("llm.ungrounded_diagnosis", violating_fields=["short_answer"])
                raise ApplicationError(
                    code="LLM_DIAGNOSIS_POLICY_VIOLATION", status_code=422
                ) from exc

            def is_safe(field_value: object) -> bool:
                try:
                    reject_ungrounded_diagnosis(field_value)
                except ValueError:
                    return False
                return True

            updates: dict[str, object] = {}
            for field_name in (
                "answer_sections",
                "explanation_points",
                "next_steps",
                "follow_up_questions",
                "evidence_used",
                "general_precautions",
            ):
                items = getattr(value, field_name)
                filtered = [item for item in items if is_safe(item)]
                if len(filtered) != len(items):
                    updates[field_name] = filtered
            for field_name in ("details", "treatment", "reminder_proposal"):
                field_value = getattr(value, field_name)
                if field_value is not None and not is_safe(field_value):
                    updates[field_name] = None
            if value.retake_advice is not None:
                reasons = [item for item in value.retake_advice.reason_codes if is_safe(item)]
                instructions = [item for item in value.retake_advice.instructions if is_safe(item)]
                if len(reasons) != len(value.retake_advice.reason_codes) or len(
                    instructions
                ) != len(value.retake_advice.instructions):
                    updates["retake_advice"] = value.retake_advice.model_copy(
                        update={"reason_codes": reasons, "instructions": instructions}
                    )
            sanitized = value.model_copy(update=updates)
            if updates:
                logger.warning(
                    "llm.ungrounded_diagnosis_fields_removed",
                    violating_fields=sorted(updates),
                )
            try:
                reject_ungrounded_diagnosis(sanitized)
            except ValueError as exc:
                raise ApplicationError(
                    code="LLM_DIAGNOSIS_POLICY_VIOLATION", status_code=422
                ) from exc
            return sanitized
        authorized_by_id = {
            str(item.data.get("assessment_id")): str(item.data.get("primary_disease", ""))
            for item in context.verified_context
            if ChatService._is_classifier_authority_entry(item)
        }
        authorized_names: tuple[str, ...] = tuple(authorized_by_id.values())
        if discussion is not None:
            supplied_id = str(discussion.assessment_id)
            if supplied_id not in authorized_by_id:
                raise ApplicationError(code="LLM_DIAGNOSIS_POLICY_VIOLATION", status_code=422)
            authorized_names = authorized_names + (discussion.disease_name,)
        try:
            reject_ungrounded_diagnosis(
                value.model_copy(update={"diagnosis_discussion": None}),
                authorized_disease_names=authorized_names,
            )
        except ValueError as exc:
            logger.warning(
                "llm.diagnosis_context_exceeded",
                violating_fields=ChatService._diagnosis_violation_fields(value),
            )
            raise ApplicationError(code="LLM_DIAGNOSIS_POLICY_VIOLATION", status_code=422) from exc
        return value

    @staticmethod
    def _validate_treatment_policy(
        reply: AssistantReply,
        *,
        allow_specific_treatment: bool,
    ) -> None:
        from app.integrations.llm.safety import reject_specific_treatment

        if reply.treatment is not None and not allow_specific_treatment:
            raise ApplicationError(code="LLM_TREATMENT_CONTEXT_REQUIRED", status_code=422)
        try:
            reject_specific_treatment(reply.model_copy(update={"treatment": None}))
        except ValueError as exc:
            logger.warning("llm.unstructured_specific_treatment")
            raise ApplicationError(code="LLM_TREATMENT_POLICY_VIOLATION", status_code=422) from exc

    @staticmethod
    def _diagnosis_violation_fields(reply: object) -> list[str]:
        """Return only field names for observability; never log farmer-visible text."""

        from app.integrations.llm.provider import AssistantReply
        from app.integrations.llm.safety import reject_ungrounded_diagnosis

        value = AssistantReply.model_validate(reply)
        fields: list[str] = []
        for name, field_value in value.model_dump(mode="python").items():
            try:
                reject_ungrounded_diagnosis(field_value)
            except ValueError:
                fields.append(name)
        return fields

    @staticmethod
    def _pending_reminder(
        farmer_id: UUID,
        chat: ChatSession,
        plot_id: UUID | None,
        draft: ReminderProposalDraft | None,
    ) -> ReminderProposal | None:
        if draft is None:
            return None
        return ReminderProposal(
            farmer_id=farmer_id,
            chat_id=chat.id,
            diagnosis_case_id=chat.diagnosis_case_id,
            plot_id=plot_id,
            title=draft.title,
            due_at=draft.due_at,
            recurrence_days=draft.recurrence_days,
            status="pending",
        )

    def _tools(self, farmer_id: UUID, plot_id: UUID | None) -> tuple[LLMTool, ...]:
        """Bind every tool's arguments from this chat's own context.

        Each tool is narrowly scoped and takes at most the one argument it
        cannot infer itself, per this codebase's few-thoughtful-tools policy.
        """

        tools: list[LLMTool] = []

        if plot_id is not None:

            async def get_plot_current_weather() -> str:
                try:
                    response = await self._plot_weather.current(farmer_id, plot_id)
                    return response.model_dump_json()
                except ApplicationError as exc:
                    return json.dumps({"error": exc.code})

            async def get_plot_forecast() -> str:
                try:
                    response = await self._plot_weather.forecast(farmer_id, plot_id)
                    return response.model_dump_json()
                except ApplicationError as exc:
                    return json.dumps({"error": exc.code})

            tools.extend(
                [
                    LLMTool(
                        name="get_plot_current_weather",
                        description=(
                            "Get current OpenWeather conditions for the plot already linked to "
                            "this chat. Results may be cached for up to one hour."
                        ),
                        execute=get_plot_current_weather,
                    ),
                    LLMTool(
                        name="get_plot_forecast",
                        description=(
                            "Get a freshly requested seven-day Open-Meteo forecast for the plot "
                            "already linked to this chat. A stale snapshot is returned only as a "
                            "marked fallback."
                        ),
                        execute=get_plot_forecast,
                    ),
                ]
            )

        if not isinstance(self._web_search, UnavailableWebSearchProvider):

            async def web_search(query: str) -> str:
                try:
                    results = await self._web_search.search(query, max_results=5)
                except ApplicationError as exc:
                    return json.dumps({"error": exc.code})
                return json.dumps(
                    {
                        "results": [
                            {"title": item.title, "url": item.url, "snippet": item.snippet}
                            for item in results
                        ]
                    }
                )

            tools.append(
                LLMTool(
                    name="web_search",
                    description=(
                        "Search the live public web for fresh farming information not already "
                        "in context: current prices, recent local advisories, government "
                        "schemes, or pest/disease news. Never use it for anything outside "
                        "farming."
                    ),
                    query_argument_name="query",
                    query_argument_description=(
                        "A short, specific search query in English, rephrased from the "
                        "farmer's question if needed."
                    ),
                    execute_with_query=web_search,
                )
            )

        async def list_my_farm_records() -> str:
            farms = await self._farms.list_farms(farmer_id)
            plots = await self._farms.list_plots(farmer_id, None)
            plots_by_farm: dict[UUID | None, list[Any]] = {}
            for plot in plots[:20]:
                plots_by_farm.setdefault(plot.farm_id, []).append(plot)

            async def describe(plot: Any) -> dict[str, Any]:
                crops = await self._farms.list_crops(farmer_id, plot.id)
                return {
                    "plot": plot.name,
                    "location": plot.location_label,
                    "active_crops": [
                        {
                            "name": crop.name,
                            "variety": crop.variety,
                            "stage": crop.stage,
                            "sown_or_transplanted": (
                                crop.sowing_or_transplant_date.isoformat()
                                if crop.sowing_or_transplant_date
                                else None
                            ),
                        }
                        for crop in crops
                        if crop.cycle_ended_on is None
                    ][:10],
                }

            payload: list[dict[str, Any]] = [
                {
                    "farm": farm.name,
                    "plots": [await describe(plot) for plot in plots_by_farm.get(farm.id, [])],
                }
                for farm in farms[:10]
            ]
            if plots_by_farm.get(None):
                payload.append(
                    {
                        "farm": None,
                        "plots": [await describe(plot) for plot in plots_by_farm[None]],
                    }
                )
            return json.dumps(
                {"farmer_managed_records_untrusted": True, "farms": payload}, ensure_ascii=False
            )

        tools.append(
            LLMTool(
                name="list_my_farm_records",
                description=(
                    "List the farmer's own farms, plots and currently growing crops (name, "
                    "variety, stage, sowing date). Use it before asking the farmer which crop "
                    "or plot they mean, or when advice depends on what they grow."
                ),
                execute=list_my_farm_records,
            )
        )

        return tuple(tools)

    async def _generate_title_safe(
        self,
        *,
        content: str,
        language: str,
        farmer_id: UUID,
    ) -> str | None:
        """Generate a chat title; return None on any provider error."""
        try:
            generated = await self._llm.generate_title(
                content=content,
                language=language,
                farmer_id=farmer_id,
            )
            return generated.title.strip()
        except ApplicationError:
            return self._local_title(content)

    async def _context(
        self,
        farmer_id: UUID,
        chat: ChatSession,
        query: str,
        *,
        farm_id: UUID | None,
        plot_id: UUID | None,
    ) -> PromptContext:
        context = PromptContext()
        farmer_name = await self._repository.farmer_display_name(farmer_id)
        if farmer_name is not None:
            context.add_untrusted("farmer_name", "farmer_profile", name=farmer_name)
        if farm_id is not None:
            farm = await self._farms.get_farm(farmer_id, farm_id)
            if farm is None:
                raise ApplicationError(code="FARM_NOT_FOUND", status_code=404)
            context.add_untrusted("farm_name", "farmer_record", name=farm.name)
            farm_facts = await self._canonical_memory.list_farm(farmer_id, farm.id, limit=5)
            for fact in farm_facts:
                context.add_untrusted(
                    "farm_memory",
                    "farmer_statement",
                    canonical_fact_id=str(fact.id),
                    text=fact.text,
                )
        if plot_id is not None:
            plot = await self._farms.get_plot(farmer_id, plot_id)
            if plot is None:
                raise ApplicationError(code="PLOT_NOT_FOUND", status_code=404)
            context.add_untrusted("plot_name", "farmer_record", name=plot.name)
            crops = await self._farms.list_crops(farmer_id, plot.id)
            for crop in crops:
                if crop.cycle_ended_on is None:
                    context.add_untrusted(
                        "active_crop",
                        "farmer_record",
                        crop_id=str(crop.id),
                        name=crop.name,
                        variety=crop.variety,
                        stage=crop.stage,
                    )
            activities = await self._farms.list_activities(farmer_id, plot.id, limit=5)
            for activity in activities:
                context.add_untrusted(
                    "plot_activity",
                    "farmer_record",
                    title=activity.title,
                    occurred_at=activity.occurred_at.isoformat(),
                )
            reminders = await self._reminders.list_plot_pending(farmer_id, plot.id, limit=5)
            for reminder in reminders:
                context.add_untrusted(
                    "pending_task",
                    "farmer_or_assistant_proposal",
                    title=reminder.title,
                    due_at=reminder.due_at.isoformat(),
                )
            recent_cases = await self._diagnoses.list_cases(
                farmer_id,
                plot_id=plot.id,
                limit=5,
                offset=0,
            )
            for recent_case in recent_cases:
                recent_assessment = await self._diagnoses.get_active_assessment(
                    farmer_id, recent_case.id
                )
                if recent_assessment is None:
                    continue
                context.add_verified(
                    "classifier_assessment",
                    source="trained_leaf_classifier",
                    assessment_id=str(recent_assessment.id),
                    predicted_crop=recent_assessment.predicted_crop,
                    primary_disease=recent_assessment.primary_disease,
                    confidence_label=recent_assessment.confidence_label,
                    assessed_at=recent_assessment.created_at.isoformat(),
                )
            canonical = await self._canonical_memory.list_plot(farmer_id, plot.id, limit=5)
            for fact in canonical:
                context.add_untrusted(
                    "plot_memory",
                    "farmer_statement",
                    canonical_fact_id=str(fact.id),
                    text=fact.text,
                )
            await self._verified_indexed_context(farmer_id, plot.id, query, context)

        if chat.diagnosis_case_id is not None:
            case = await self._diagnoses.get_case(farmer_id, chat.diagnosis_case_id)
            if case is None:
                raise ApplicationError(code="DIAGNOSIS_CASE_NOT_FOUND", status_code=404)
            if case.crop_id is not None:
                case_crop = await self._farms.get_crop(farmer_id, case.crop_id)
                if case_crop is None:
                    raise ApplicationError(code="CROP_NOT_FOUND", status_code=404)
                cycle_end = (
                    case_crop.cycle_ended_on.isoformat() if case_crop.cycle_ended_on else "active"
                )
                context.add_untrusted(
                    "diagnosis_linked_crop",
                    "farmer_record",
                    crop_id=str(case_crop.id),
                    name=case_crop.name,
                    variety=case_crop.variety,
                    stage=case_crop.stage,
                    cycle_ended_on=cycle_end,
                )
            assessment = await self._diagnoses.get_active_assessment(farmer_id, case.id)
            if assessment:
                context.add_verified(
                    "active_classifier_assessment",
                    source="trained_leaf_classifier",
                    assessment_id=str(assessment.id),
                    predicted_crop=assessment.predicted_crop,
                    primary_disease=assessment.primary_disease,
                    confidence_label=assessment.confidence_label,
                )
                predictions = await self._diagnoses.combined_predictions(assessment.id)
                for prediction in predictions[:3]:
                    context.add_verified(
                        "classifier_candidate",
                        source="trained_leaf_classifier",
                        rank=prediction.rank,
                        crop_name=prediction.crop_name,
                        disease_name=prediction.disease_name,
                        confidence=prediction.confidence,
                    )
            image_count = await self._diagnoses.image_count(farmer_id, case.id)
            images = await self._diagnoses.list_images(farmer_id, case.id, limit=100)
            flags = sorted({flag for image in images for flag in image.quality_flags})
            context.add_verified(
                "diagnosis_image_quality",
                image_count=image_count,
                quality_flags=flags,
            )
            assessments = await self._diagnoses.list_assessments(farmer_id, case.id, limit=5)
            for item in reversed(assessments):
                context.add_verified(
                    "classifier_assessment_history",
                    source="trained_leaf_classifier",
                    assessment_id=str(item.id),
                    predicted_crop=item.predicted_crop,
                    primary_disease=item.primary_disease,
                    confidence_label=item.confidence_label,
                    assessed_at=item.created_at.isoformat(),
                )
        return context

    async def _effective_scope(
        self, farmer_id: UUID, chat: ChatSession
    ) -> tuple[UUID | None, UUID | None]:
        """Resolve mutable links at send time rather than trusting copied chat fields."""

        if chat.diagnosis_case_id is not None:
            case = await self._diagnoses.get_case(farmer_id, chat.diagnosis_case_id)
            if case is None:
                raise ApplicationError(code="DIAGNOSIS_CASE_NOT_FOUND", status_code=404)
            return case.farm_id, case.plot_id
        connection = await self._canonical_memory.get_connection(farmer_id, chat.id)
        if connection is not None:
            return connection.farm_id, connection.plot_id
        return chat.farm_id, chat.plot_id

    @staticmethod
    def _response(
        chat: ChatSession,
        effective_scope: tuple[UUID | None, UUID | None],
    ) -> ChatResponse:
        farm_id, plot_id = effective_scope
        return ChatResponse.model_validate(chat).model_copy(
            update={
                "effective_farm_id": farm_id,
                "effective_plot_id": plot_id,
            }
        )

    async def _verified_indexed_context(
        self, farmer_id: UUID, plot_id: UUID, query: str, context: PromptContext
    ) -> None:
        """Hydrate semantic hits only from canonical PostgreSQL rows."""

        try:
            remote = await self._memory.search(
                scope=MemoryScope(farmer_id, MemoryScopeType.PLOT, plot_id),
                query=query,
                limit=10,
            )
        except ApplicationError:
            return
        canonical = await self._canonical_memory.list_plot(farmer_id, plot_id, limit=100)
        by_provider_id = {
            fact.provider_memory_id: fact
            for fact in canonical
            if fact.provider_memory_id and fact.index_status == "indexed"
        }
        for item in remote:
            fact = by_provider_id.get(item.id)
            if fact is not None:
                context.add_untrusted(
                    "semantic_plot_memory",
                    "farmer_statement",
                    canonical_fact_id=str(fact.id),
                    text=fact.text,
                )

    async def _validate_scope(
        self, farmer_id: UUID, data: ChatCreate
    ) -> tuple[UUID | None, UUID | None, UUID | None]:
        if data.farm_id is not None and await self._farms.get_farm(farmer_id, data.farm_id) is None:
            raise ApplicationError(code="FARM_NOT_FOUND", status_code=404)
        if data.plot_id is not None:
            plot = await self._farms.get_plot(farmer_id, data.plot_id)
            if plot is None:
                raise ApplicationError(code="PLOT_NOT_FOUND", status_code=404)
            if data.farm_id is not None and data.farm_id != plot.farm_id:
                raise ApplicationError(code="PLOT_NOT_IN_FARM", status_code=409)
        if data.diagnosis_case_id is not None:
            case = await self._diagnoses.get_case(farmer_id, data.diagnosis_case_id)
            if case is None:
                raise ApplicationError(code="DIAGNOSIS_CASE_NOT_FOUND", status_code=404)
            return case.farm_id, case.plot_id, case.id
        return data.farm_id, data.plot_id, None

    async def _chat(
        self, farmer_id: UUID, chat_id: UUID, *, for_update: bool = False
    ) -> ChatSession:
        chat = await self._repository.get_chat(farmer_id, chat_id, for_update=for_update)
        if chat is None:
            raise ApplicationError(code="CHAT_NOT_FOUND", status_code=404)
        return chat

    @staticmethod
    def _instructions(
        language: SupportedLanguage | None,
        *,
        force_out_of_scope: bool = False,
        allow_diagnosis: bool = False,
        allow_specific_treatment: bool = False,
    ) -> str:
        """Thin, test-stable alias; the real prompt lives in :mod:`app.modules.chats.prompts`."""

        return build_instructions(
            language,
            force_out_of_scope=force_out_of_scope,
            allow_diagnosis=allow_diagnosis,
            allow_specific_treatment=allow_specific_treatment,
        )

    @staticmethod
    def _input(
        recent: list[ChatMessage],
        context: PromptContext,
        current_question: str,
        *,
        scope_gate: str = "in_scope",
    ) -> str:
        """Thin, test-stable alias; the real envelope lives in :mod:`app.modules.chats.prompts`."""

        return build_input_envelope(recent, context, current_question, scope_gate=scope_gate)

    @staticmethod
    def _local_title(content: str) -> str:
        words = content.split()
        title = " ".join(words[:8])
        return title[:147] + ("..." if len(title) > 147 else "")
