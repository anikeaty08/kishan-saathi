"""Request-scoped telephony dependency assembly."""

import hmac
from typing import Annotated

from fastapi import Depends, Header
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.dependencies import get_app_settings, get_calling_provider, get_db_session
from app.core.errors import ApplicationError
from app.integrations.audio.calls_provider import CallingProvider
from app.modules.chats.dependencies import get_chat_service
from app.modules.chats.repository import ChatRepository
from app.modules.chats.service import ChatService
from app.modules.users.repository import SqlAlchemyUserRepository
from app.modules.voice.calls_repository import VoiceCallRepository
from app.modules.voice.calls_service import VoiceCallingService


def get_voice_calling_service(
    settings: Annotated[Settings, Depends(get_app_settings)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    provider: Annotated[CallingProvider, Depends(get_calling_provider)],
    chat_service: Annotated[ChatService, Depends(get_chat_service)],
) -> VoiceCallingService:
    return VoiceCallingService(
        settings=settings,
        provider=provider,
        calls=VoiceCallRepository(session),
        chats=ChatRepository(session),
        chat_service=chat_service,
        users=SqlAlchemyUserRepository(session),
    )


def require_post_call_signature_header(
    elevenlabs_signature: Annotated[str | None, Header(alias="ElevenLabs-Signature")] = None,
) -> str:
    """Fail closed before any DB-touching dependency resolves (see the
    blanket auth-boundary audit in ``tests/contract/test_all_routes_auth.py``,
    which asserts no SQL happens on an auth-boundary failure for any route).
    """

    if elevenlabs_signature is None:
        raise ApplicationError(code="VOICE_CALL_WEBHOOK_SIGNATURE_INVALID", status_code=401)
    return elevenlabs_signature


def require_elevenlabs_shared_secret(
    settings: Annotated[Settings, Depends(get_app_settings)],
    authorization: Annotated[str | None, Header()] = None,
) -> None:
    """Authenticate ElevenLabs' own calls into us (no farmer JWT on these).

    Configured as the "API key" on the agent's Custom LLM settings, sent as
    a standard ``Authorization: Bearer <secret>`` header.
    """

    expected = settings.elevenlabs_inbound_shared_secret.get_secret_value()
    if not expected:
        raise ApplicationError(code="VOICE_CALL_PROVIDER_NOT_CONFIGURED", status_code=503)
    provided = ""
    if authorization is not None and authorization.startswith("Bearer "):
        provided = authorization.removeprefix("Bearer ")
    if not provided or not hmac.compare_digest(provided, expected):
        raise ApplicationError(code="VOICE_CALL_WEBHOOK_SIGNATURE_INVALID", status_code=401)
