import httpx
import pytest

from app.integrations.audio.openai_realtime import OpenAIRealtime


@pytest.mark.asyncio
async def test_tamil_call_uses_selected_language_and_faster_speech() -> None:
    bodies: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        bodies.append(request.content.decode())
        return httpx.Response(
            201, text="v=0\r\n", headers={"Location": "/v1/realtime/calls/rtc_test"}
        )

    http = httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="https://api.openai.com/v1/"
    )
    provider = OpenAIRealtime("test-key", http=http)
    try:
        await provider.create("v=0\r\n", "ta")
    finally:
        await provider.close()
    assert '"languages": ["ta", "en"]' in bodies[0]
    assert '"speed": 1.2' in bodies[0]
    assert "selected language (ta)" in bodies[0]
