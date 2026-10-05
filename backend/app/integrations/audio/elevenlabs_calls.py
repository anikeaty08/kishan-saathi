"""ElevenLabs Conversational AI telephony: outbound calls and webhook auth.

This is deliberately separate from :mod:`app.integrations.audio.elevenlabs`
(speech-to-text/text-to-speech for the in-app voice turn): phone calls are a
distinct capability with their own provider, their own configuration, and
their own failure modes.
"""

import hashlib
import hmac
import json
import time
from typing import Any

import httpx

from app.core.config import Settings
from app.core.errors import ApplicationError

_OUTBOUND_CALL_URL = "https://api.elevenlabs.io/v1/convai/sip-trunk/outbound-call"
_SIGNATURE_TOLERANCE_SECONDS = 30 * 60


class ElevenLabsCallingProvider:
    """Start outbound Saathi calls and verify ElevenLabs' signed webhooks."""

    def __init__(self, settings: Settings, *, http_client: httpx.AsyncClient | None = None) -> None:
        self._api_key = settings.elevenlabs_api_key
        self._agent_id = settings.elevenlabs_agent_id
        self._agent_phone_number_id = settings.elevenlabs_agent_phone_number_id
        self._webhook_secret = settings.elevenlabs_webhook_secret.get_secret_value()
        self._http = http_client or httpx.AsyncClient(
            timeout=settings.external_request_timeout_seconds
        )
        self._owns_http_client = http_client is None

    async def start_outbound_call(
        self, *, to_number: str, custom_llm_extra_body: dict[str, str]
    ) -> str:
        """Place one outbound call and return ElevenLabs' conversation id.

        ``custom_llm_extra_body`` is forwarded verbatim as ``elevenlabs_extra_body``
        on every Custom-LLM turn request for this conversation (see
        https://elevenlabs.io/docs/agents-platform/customization/llm/custom-llm) —
        this is how the custom-LLM endpoint learns which farmer and chat a given
        call belongs to, since that endpoint carries no farmer JWT.
        """

        try:
            response = await self._http.post(
                _OUTBOUND_CALL_URL,
                headers={"xi-api-key": self._api_key, "Content-Type": "application/json"},
                json={
                    "agent_id": self._agent_id,
                    "agent_phone_number_id": self._agent_phone_number_id,
                    "to_number": to_number,
                    "conversation_initiation_client_data": {
                        "custom_llm_extra_body": custom_llm_extra_body,
                    },
                },
            )
        except (httpx.TimeoutException, httpx.NetworkError) as exc:
            raise ApplicationError(
                code="VOICE_CALL_PROVIDER_TEMPORARILY_UNAVAILABLE", status_code=503
            ) from exc
        if response.status_code == 401:
            raise ApplicationError(
                code="VOICE_CALL_PROVIDER_AUTHENTICATION_FAILED", status_code=503
            )
        if response.status_code >= 500 or response.status_code == 429:
            raise ApplicationError(
                code="VOICE_CALL_PROVIDER_TEMPORARILY_UNAVAILABLE", status_code=503
            )
        if response.status_code != 200:
            raise ApplicationError(code="VOICE_CALL_PROVIDER_ERROR", status_code=502)
        try:
            payload = response.json()
            success = payload["success"]
            conversation_id = payload["conversation_id"]
        except (ValueError, KeyError, TypeError) as exc:
            raise ApplicationError(
                code="VOICE_CALL_PROVIDER_INVALID_RESPONSE", status_code=502
            ) from exc
        if not success or not isinstance(conversation_id, str) or not conversation_id:
            raise ApplicationError(code="VOICE_CALL_PROVIDER_ERROR", status_code=502)
        return conversation_id

    def verify_post_call_webhook(self, *, raw_body: bytes, signature_header: str) -> dict[str, Any]:
        """Verify ElevenLabs' ``elevenlabs-signature`` header and return the parsed event.

        Format: ``t=<unix-seconds>,v0=<hex hmac-sha256 of "{t}.{raw_body}">``.
        Mirrors ElevenLabs' own SDK verification exactly (timestamp tolerance,
        message construction, digest), not a simplified approximation.
        """

        timestamp: str | None = None
        signature: str | None = None
        for part in signature_header.split(","):
            if part.startswith("t="):
                timestamp = part[2:]
            elif part.startswith("v0="):
                signature = part
        if timestamp is None or signature is None:
            raise ApplicationError(code="VOICE_CALL_WEBHOOK_SIGNATURE_INVALID", status_code=401)
        try:
            request_timestamp_ms = int(timestamp) * 1000
        except ValueError as exc:
            raise ApplicationError(
                code="VOICE_CALL_WEBHOOK_SIGNATURE_INVALID", status_code=401
            ) from exc
        tolerance_ms = int(time.time() * 1000) - _SIGNATURE_TOLERANCE_SECONDS * 1000
        if request_timestamp_ms < tolerance_ms:
            raise ApplicationError(code="VOICE_CALL_WEBHOOK_TIMESTAMP_EXPIRED", status_code=401)
        message = f"{timestamp}.{raw_body.decode('utf-8')}"
        expected = "v0=" + hmac.new(
            self._webhook_secret.encode("utf-8"), message.encode("utf-8"), hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(expected, signature):
            raise ApplicationError(code="VOICE_CALL_WEBHOOK_SIGNATURE_INVALID", status_code=401)
        try:
            event = json.loads(raw_body)
        except ValueError as exc:
            raise ApplicationError(
                code="VOICE_CALL_WEBHOOK_PAYLOAD_INVALID", status_code=400
            ) from exc
        if not isinstance(event, dict):
            raise ApplicationError(code="VOICE_CALL_WEBHOOK_PAYLOAD_INVALID", status_code=400)
        return event

    async def close(self) -> None:
        if self._owns_http_client:
            await self._http.aclose()
