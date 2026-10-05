"""Tests for the ElevenLabs telephony transport: outbound calls and the
signed post-call webhook (HMAC ``t=...,v0=...``, mirroring ElevenLabs' own
SDK verification)."""

import hashlib
import hmac
import json
import time
from typing import Any

import httpx
import pytest

from app.core.config import Settings
from app.core.errors import ApplicationError
from app.integrations.audio.elevenlabs_calls import ElevenLabsCallingProvider

_SETTINGS = Settings(
    _env_file=None,
    elevenlabs_api_key="key-123",
    elevenlabs_voice_id="voice-123",
    elevenlabs_agent_id="agent-123",
    elevenlabs_agent_phone_number_id="phone-123",
    elevenlabs_webhook_secret="webhook-secret",
    elevenlabs_inbound_shared_secret="shared-secret",
)


@pytest.mark.asyncio
async def test_outbound_call_sends_custom_llm_extra_body_and_returns_conversation_id() -> None:
    seen: dict[str, Any] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        assert request.headers["xi-api-key"] == "key-123"
        return httpx.Response(200, json={"success": True, "conversation_id": "conv-1"})

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = ElevenLabsCallingProvider(_SETTINGS, http_client=http)

    conversation_id = await provider.start_outbound_call(
        to_number="+919876543210",
        custom_llm_extra_body={"farmer_id": "f-1", "chat_id": "c-1"},
    )

    assert conversation_id == "conv-1"
    body = seen["body"]
    assert body["agent_id"] == "agent-123"
    assert body["agent_phone_number_id"] == "phone-123"
    assert body["to_number"] == "+919876543210"
    assert body["conversation_initiation_client_data"]["custom_llm_extra_body"] == {
        "farmer_id": "f-1",
        "chat_id": "c-1",
    }
    await http.aclose()


@pytest.mark.asyncio
async def test_outbound_call_maps_authentication_failure() -> None:
    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(401)))
    provider = ElevenLabsCallingProvider(_SETTINGS, http_client=http)

    with pytest.raises(ApplicationError) as raised:
        await provider.start_outbound_call(to_number="+919876543210", custom_llm_extra_body={})

    assert raised.value.code == "VOICE_CALL_PROVIDER_AUTHENTICATION_FAILED"
    await http.aclose()


@pytest.mark.asyncio
async def test_outbound_call_rejects_unsuccessful_response() -> None:
    http = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(200, json={"success": False, "conversation_id": None})
        )
    )
    provider = ElevenLabsCallingProvider(_SETTINGS, http_client=http)

    with pytest.raises(ApplicationError) as raised:
        await provider.start_outbound_call(to_number="+919876543210", custom_llm_extra_body={})

    assert raised.value.code == "VOICE_CALL_PROVIDER_ERROR"
    await http.aclose()


def test_verify_post_call_webhook_accepts_a_correctly_signed_event() -> None:
    provider = ElevenLabsCallingProvider(_SETTINGS, http_client=httpx.AsyncClient())
    body = json.dumps({"type": "post_call_transcription", "data": {"conversation_id": "c"}})
    raw_body = body.encode("utf-8")
    timestamp = int(time.time())
    message = f"{timestamp}.{body}"
    digest = hmac.new(
        b"webhook-secret", message.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    header = f"t={timestamp},v0={digest}"

    event = provider.verify_post_call_webhook(raw_body=raw_body, signature_header=header)

    assert event["type"] == "post_call_transcription"


def test_verify_post_call_webhook_rejects_a_bad_signature() -> None:
    provider = ElevenLabsCallingProvider(_SETTINGS, http_client=httpx.AsyncClient())
    raw_body = b'{"type": "post_call_transcription"}'
    timestamp = int(time.time())
    header = f"t={timestamp},v0=deadbeef"

    with pytest.raises(ApplicationError) as raised:
        provider.verify_post_call_webhook(raw_body=raw_body, signature_header=header)

    assert raised.value.code == "VOICE_CALL_WEBHOOK_SIGNATURE_INVALID"


def test_verify_post_call_webhook_rejects_an_expired_timestamp() -> None:
    provider = ElevenLabsCallingProvider(_SETTINGS, http_client=httpx.AsyncClient())
    body = '{"type": "post_call_transcription"}'
    raw_body = body.encode("utf-8")
    old_timestamp = int(time.time()) - 31 * 60
    message = f"{old_timestamp}.{body}"
    digest = hmac.new(
        b"webhook-secret", message.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    header = f"t={old_timestamp},v0={digest}"

    with pytest.raises(ApplicationError) as raised:
        provider.verify_post_call_webhook(raw_body=raw_body, signature_header=header)

    assert raised.value.code == "VOICE_CALL_WEBHOOK_TIMESTAMP_EXPIRED"


def test_verify_post_call_webhook_rejects_a_missing_signature_part() -> None:
    provider = ElevenLabsCallingProvider(_SETTINGS, http_client=httpx.AsyncClient())

    with pytest.raises(ApplicationError) as raised:
        provider.verify_post_call_webhook(raw_body=b"{}", signature_header="v0=onlythis")

    assert raised.value.code == "VOICE_CALL_WEBHOOK_SIGNATURE_INVALID"
