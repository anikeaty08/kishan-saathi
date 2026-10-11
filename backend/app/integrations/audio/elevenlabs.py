"""ElevenLabs speech adapter: low-latency streaming TTS and STT.

Backs the existing per-turn voice loop (record -> transcribe -> reply ->
speak) that the mobile app already drives through
``VoiceService.speech_stream``. Streaming starts as soon as the first audio
chunk is ready rather than waiting for the full clip, which is what keeps a
voice turn feeling real-time; true full-duplex (concurrent listen-and-speak,
as in a live phone call) needs ElevenLabs' Conversational AI agent plus a
telephony number and is out of scope until that account-level setup exists.
"""

from collections.abc import AsyncIterator
from typing import Any

import httpx
import structlog

from app.core.config import Settings
from app.core.errors import ApplicationError
from app.integrations.audio.provider import (
    AudioTranscriptionRequest,
    AudioTranscriptionResult,
    SpeechSynthesisRequest,
    SpeechSynthesisResult,
    SpeechSynthesisStream,
)

_BASE_URL = "https://api.elevenlabs.io"
logger = structlog.get_logger(__name__)


class ElevenLabsAudioProvider:
    """Speech-to-text and low-latency streaming text-to-speech via ElevenLabs."""

    def __init__(self, settings: Settings, *, http_client: httpx.AsyncClient | None = None) -> None:
        self._api_key = settings.elevenlabs_api_key
        self._voice_id = settings.elevenlabs_voice_id
        self._tts_model = settings.elevenlabs_tts_model_id
        self._stt_model = settings.elevenlabs_stt_model_id
        self._streaming_latency = settings.elevenlabs_streaming_latency
        self._http = http_client or httpx.AsyncClient(
            timeout=settings.external_request_timeout_seconds
        )
        self._owns_http_client = http_client is None

    async def transcribe(self, request: AudioTranscriptionRequest) -> AudioTranscriptionResult:
        data: dict[str, str] = {"model_id": self._stt_model}
        if request.language_hint:
            data["language_code"] = request.language_hint
        try:
            response = await self._http.post(
                f"{_BASE_URL}/v1/speech-to-text",
                headers={"xi-api-key": self._api_key},
                data=data,
                files={"file": (request.filename, request.content, request.content_type)},
            )
        except (httpx.TimeoutException, httpx.NetworkError) as exc:
            raise _network_error(exc) from exc
        _raise_for_status(response)
        try:
            payload = response.json()
            text = payload["text"]
        except (ValueError, KeyError, TypeError) as exc:
            raise ApplicationError(code="VOICE_PROVIDER_INVALID_RESPONSE", status_code=502) from exc
        if not isinstance(text, str) or not text.strip():
            raise ApplicationError(code="VOICE_PROVIDER_INVALID_RESPONSE", status_code=502)
        return AudioTranscriptionResult(text=text.strip(), model=self._stt_model)

    async def synthesize(self, request: SpeechSynthesisRequest) -> SpeechSynthesisResult:
        try:
            response = await self._http.post(
                f"{_BASE_URL}/v1/text-to-speech/{self._voice_id}",
                headers={"xi-api-key": self._api_key, "Accept": "audio/mpeg"},
                params={"optimize_streaming_latency": self._streaming_latency},
                json=self._synthesis_body(request.text),
            )
        except (httpx.TimeoutException, httpx.NetworkError) as exc:
            raise _network_error(exc) from exc
        _raise_for_status(response)
        if not response.content:
            raise ApplicationError(code="VOICE_AUDIO_EMPTY", status_code=502)
        return SpeechSynthesisResult(
            content=response.content,
            media_type="audio/mpeg",
            model=self._tts_model,
            voice=self._voice_id,
        )

    async def synthesize_stream(self, request: SpeechSynthesisRequest) -> SpeechSynthesisStream:
        url = f"{_BASE_URL}/v1/text-to-speech/{self._voice_id}/stream"
        body = self._synthesis_body(request.text)
        first_chunk = await self._first_chunk_or_raise(url, body)

        async def content() -> AsyncIterator[bytes]:
            yield first_chunk[0]
            async for chunk in first_chunk[1]:
                if chunk:
                    yield chunk

        return SpeechSynthesisStream(
            content=content(),
            media_type="audio/mpeg",
            model=self._tts_model,
            voice=self._voice_id,
        )

    async def _first_chunk_or_raise(
        self, url: str, body: dict[str, Any]
    ) -> tuple[bytes, AsyncIterator[bytes]]:
        """Open the stream and validate status before yielding anything.

        Reading the first chunk here (rather than inside the returned
        generator) means a provider error surfaces immediately as an
        ``ApplicationError``, not as a broken mid-stream response the caller
        has already started forwarding.
        """
        request = self._http.build_request(
            "POST",
            url,
            headers={"xi-api-key": self._api_key, "Accept": "audio/mpeg"},
            params={"optimize_streaming_latency": self._streaming_latency},
            json=body,
        )
        try:
            response = await self._http.send(request, stream=True)
        except (httpx.TimeoutException, httpx.NetworkError) as exc:
            raise _network_error(exc) from exc
        try:
            if not response.is_success:
                await response.aread()  # make the error body available for diagnosis
            _raise_for_status(response)
            iterator = response.aiter_bytes()
            try:
                first = await anext(iterator)
            except StopAsyncIteration:
                raise ApplicationError(code="VOICE_AUDIO_EMPTY", status_code=502) from None
        except BaseException:
            await response.aclose()
            raise
        return first, _closing(iterator, response)

    def _synthesis_body(self, text: str) -> dict[str, Any]:
        return {
            "text": text,
            "model_id": self._tts_model,
            "voice_settings": {"stability": 0.5, "similarity_boost": 0.75},
        }

    async def close(self) -> None:
        if self._owns_http_client:
            await self._http.aclose()


async def _closing(
    iterator: AsyncIterator[bytes], response: httpx.Response
) -> AsyncIterator[bytes]:
    try:
        async for chunk in iterator:
            yield chunk
    finally:
        await response.aclose()


def _network_error(exc: Exception) -> ApplicationError:
    del exc
    return ApplicationError(code="VOICE_PROVIDER_TEMPORARILY_UNAVAILABLE", status_code=503)


def _raise_for_status(response: httpx.Response) -> None:
    if response.is_success:
        return
    provider_code = _provider_code(response)
    logger.warning(
        "elevenlabs.request_failed",
        status_code=response.status_code,
        provider_code=provider_code,
    )
    # Free ElevenLabs plans cannot use library voices through the API; this needs an
    # account change (paid plan or an owned voice), not a retry.
    if response.status_code == 402 or provider_code in {
        "free_users_not_allowed",
        "paid_plan_required",
    }:
        raise ApplicationError(code="VOICE_PROVIDER_PLAN_REQUIRED", status_code=503)
    if response.status_code == 401:
        raise ApplicationError(code="VOICE_PROVIDER_AUTHENTICATION_FAILED", status_code=503)
    if response.status_code == 429:
        raise ApplicationError(code="VOICE_PROVIDER_TEMPORARILY_UNAVAILABLE", status_code=503)
    if response.status_code == 422:
        raise ApplicationError(code="VOICE_PROVIDER_REJECTED_INPUT", status_code=422)
    if response.status_code >= 500:
        raise ApplicationError(code="VOICE_PROVIDER_ERROR", status_code=502)
    raise ApplicationError(code="VOICE_PROVIDER_ERROR", status_code=502)


def _provider_code(response: httpx.Response) -> str | None:
    """ElevenLabs' machine-readable error status (e.g. voice_not_found); never free text."""

    try:
        detail = response.json().get("detail")
    except (httpx.ResponseNotRead, ValueError, AttributeError):
        return None
    if isinstance(detail, list):
        return "request_validation_error"
    if not isinstance(detail, dict):
        return None
    for key in ("status", "code", "type"):
        value = detail.get(key)
        if isinstance(value, str) and value.replace("_", "").isalnum():
            return value
    return None
