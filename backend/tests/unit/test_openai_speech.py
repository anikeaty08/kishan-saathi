import base64
from collections.abc import AsyncIterator

import pytest
from fastapi import FastAPI
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient

from app.core.errors import ApplicationError
from app.integrations.audio.openai_realtime import RealtimeEvent
from app.integrations.audio.openai_speech import (
    OpenAIAudioProvider,
    _rendered_audio,
    _speech_segments,
    _wav,
)
from app.integrations.audio.provider import SpeechSynthesisRequest, SpeechSynthesisResult


async def _events(transcript: str) -> AsyncIterator[RealtimeEvent]:
    yield {"type": "response.output_audio.delta", "delta": base64.b64encode(b"\x00\x00").decode()}
    yield {"type": "response.output_audio_transcript.done", "transcript": transcript}
    yield {"type": "response.done", "response": {"status": "completed"}}


@pytest.mark.asyncio
async def test_render_releases_speech_as_wave() -> None:
    audio = await _rendered_audio(_events("Check the soil first."))
    assert audio[:4] == b"RIFF"
    assert audio[-2:] == b"\x00\x00"


@pytest.mark.asyncio
async def test_render_does_not_require_exact_output_transcript() -> None:
    audio = await _rendered_audio(_events("Use two and a half millilitres."))
    assert audio.startswith(b"RIFF")


@pytest.mark.asyncio
async def test_render_rejects_empty_or_failed_provider_output() -> None:
    async def empty() -> AsyncIterator[RealtimeEvent]:
        yield {"type": "response.done", "response": {"status": "completed"}}

    async def failed() -> AsyncIterator[RealtimeEvent]:
        yield {
            "type": "response.output_audio.delta",
            "delta": base64.b64encode(b"\x00\x00").decode(),
        }
        yield {"type": "response.done", "response": {"status": "failed"}}

    for events in (empty(), failed()):
        with pytest.raises(ApplicationError, match="VOICE_PROVIDER_FAILED"):
            await _rendered_audio(events)


class FakeRenderingProvider(OpenAIAudioProvider):
    def __init__(self) -> None:
        super().__init__("test-key")
        self.requests: list[str] = []

    async def synthesize(self, request: SpeechSynthesisRequest) -> SpeechSynthesisResult:
        self.requests.append(request.text)
        return SpeechSynthesisResult(_wav(b"\x00\x00" * 24000), "audio/wav", "test", "marin")


@pytest.mark.asyncio
async def test_long_speech_streams_segments_without_waiting_for_full_reply() -> None:
    text = ("தமிழ் மொழியில் பேசுங்கள். " * 35).strip()
    provider = FakeRenderingProvider()
    try:
        stream = await provider.synthesize_stream(SpeechSynthesisRequest(text=text))
        assert stream.media_type == "audio/mpeg"
        chunks = stream.content
        first = await anext(chunks)
        assert first
        assert type(first) is bytes
        assert len(provider.requests) == 1
        remaining = [chunk async for chunk in chunks]
        assert remaining
        assert all(type(chunk) is bytes for chunk in remaining)
        assert len(provider.requests) > 1
        assert " ".join(provider.requests) == text
    finally:
        await provider.close()


def test_encoded_speech_can_be_streamed_in_an_http_response() -> None:
    app = FastAPI()
    provider = FakeRenderingProvider()

    @app.get("/speech")
    async def speech() -> StreamingResponse:
        stream = await provider.synthesize_stream(SpeechSynthesisRequest(text="Hello there."))
        return StreamingResponse(stream.content, media_type=stream.media_type)

    with TestClient(app) as client:
        response = client.get("/speech")
    assert response.status_code == 200
    assert response.headers["content-type"] == "audio/mpeg"
    assert len(response.content) > 1000


def test_speech_segments_preserve_tamil_text_and_quantities() -> None:
    text = ("தண்ணீர் அளவு 2.5 லிட்டர். " * 30).strip()
    segments = _speech_segments(text)
    assert len(segments) > 1
    assert " ".join(segments) == text
    assert all(len(segment) <= 260 for segment in segments)
