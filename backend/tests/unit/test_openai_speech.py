import base64
from collections.abc import AsyncIterator

import pytest

from app.core.errors import ApplicationError
from app.integrations.audio.openai_realtime import RealtimeEvent
from app.integrations.audio.openai_speech import _verified_audio


async def _events(transcript: str) -> AsyncIterator[RealtimeEvent]:
    yield {"type": "response.output_audio.delta", "delta": base64.b64encode(b"\x00\x00").decode()}
    yield {"type": "response.output_audio_transcript.done", "transcript": transcript}
    yield {"type": "response.done", "response": {"status": "completed"}}


@pytest.mark.asyncio
async def test_render_releases_verified_speech_as_wave() -> None:
    audio = await _verified_audio(_events("Check the soil first."), "**Check the soil first.**")
    assert audio[:4] == b"RIFF"
    assert audio[-2:] == b"\x00\x00"


@pytest.mark.parametrize("transcript", ["Use 25 mL.", "Use 2,5 mL.", "Use 2.5 mL now."])
@pytest.mark.asyncio
async def test_render_rejects_changed_quantities_and_additions(transcript: str) -> None:
    with pytest.raises(ApplicationError, match="VOICE_RENDER_NOT_VERIFIED"):
        await _verified_audio(_events(transcript), "Use 2.5 mL.")
