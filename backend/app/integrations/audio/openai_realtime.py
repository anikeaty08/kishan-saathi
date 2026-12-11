"""OpenAI WebRTC signaling and server-side control transport."""

import json
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Protocol

import httpx
from websockets.asyncio.client import ClientConnection, connect

RealtimeEvent = dict[str, object]
MODEL = "gpt-realtime-2.1"


class RealtimeConnection(Protocol):
    def __aiter__(self) -> AsyncIterator[RealtimeEvent]: ...
    async def send(self, event: RealtimeEvent) -> None: ...


class OpenAIConnection:
    def __init__(self, socket: ClientConnection) -> None:
        self._socket = socket

    async def __aiter__(self) -> AsyncIterator[RealtimeEvent]:
        async for raw in self._socket:
            event = json.loads(raw)
            if isinstance(event, dict) and isinstance(event.get("type"), str):
                yield event

    async def send(self, event: RealtimeEvent) -> None:
        await self._socket.send(json.dumps(event))


class OpenAIRealtime:
    def __init__(self, api_key: str, http: httpx.AsyncClient | None = None) -> None:
        self._headers = {"Authorization": f"Bearer {api_key}"}
        self._http = http or httpx.AsyncClient(
            base_url="https://api.openai.com/v1", timeout=httpx.Timeout(8.0)
        )

    async def create(self, offer: str, language: str) -> tuple[str, str]:
        transcription: dict[str, object] = {"model": "gpt-live-transcribe"}
        if len(language) == 2 and language != "en":
            transcription["languages"] = [language, "en"]
        session = {
            "type": "realtime",
            "model": MODEL,
            "instructions": (
                f"You are Saathi. Speak in the farmer's selected language ({language}). "
                "Keep replies brief. Never give farming advice directly."
            ),
            "tools": [],
            "audio": {
                "input": {
                    "transcription": transcription,
                    "turn_detection": {
                        "type": "semantic_vad",
                        "eagerness": "medium",
                        "create_response": False,
                        "interrupt_response": True,
                    },
                },
                "output": {"voice": "marin", "speed": 1.2},
            },
        }
        result = await self._http.post(
            "realtime/calls",
            headers=self._headers,
            files={
                "sdp": (None, offer, "application/sdp"),
                "session": (None, json.dumps(session), "application/json"),
            },
        )
        result.raise_for_status()
        call_id = result.headers.get("Location", "").rsplit("/", 1)[-1]
        if not re.fullmatch(r"rtc_[A-Za-z0-9_-]{1,120}", call_id):
            raise ValueError("Invalid OpenAI call identifier")
        if not result.text.startswith("v=0"):
            await self.hang_up(call_id)
            raise ValueError("Invalid OpenAI SDP answer")
        return call_id, result.text

    @asynccontextmanager
    async def attach(self, call_id: str) -> AsyncIterator[RealtimeConnection]:
        async with connect(
            f"wss://api.openai.com/v1/realtime?call_id={call_id}",
            additional_headers=self._headers,
            open_timeout=5,
            close_timeout=2,
        ) as socket:
            yield OpenAIConnection(socket)

    async def hang_up(self, call_id: str) -> None:
        response = await self._http.post(f"realtime/calls/{call_id}/hangup", headers=self._headers)
        if response.status_code != 404:
            response.raise_for_status()

    async def close(self) -> None:
        await self._http.aclose()
