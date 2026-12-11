"""Direct OpenAI Responses API transport.

Implements :class:`app.integrations.bedrock.client.ConverseTransport`, so every
existing provider (chat, leaf-vision diagnosis, progression comparison) runs
unchanged against an OpenAI model. Only the wire format differs, and that
translation lives entirely here.

Requests are sent with ``store: false``: farmer messages and leaf photos are not
kept as retrievable response objects. Because nothing is stored, a reasoning
model's encrypted reasoning items are carried through the tool loop as opaque
``reasoningContent`` blocks and sent back unchanged on the next turn.
"""

import asyncio
import json
from typing import Any

import httpx

from app.core.config import Settings
from app.integrations.bedrock.client import BedrockFailure, BedrockFailureKind, BedrockResponse

_API_URL = "https://api.openai.com/v1/responses"
# Reasoning tokens count toward max_output_tokens. Callers size maxTokens for the
# visible answer only, so leave room for reasoning on top of it.
_REASONING_TOKEN_ALLOWANCE = 4000


class OpenAIDirectClient:
    """Call an OpenAI model, translating to/from Bedrock's Converse shape."""

    def __init__(self, settings: Settings, *, http_client: httpx.AsyncClient | None = None) -> None:
        self._api_key = settings.openai_api_key.get_secret_value().strip()
        self._reasoning_effort = settings.openai_reasoning_effort
        self._http = http_client or httpx.AsyncClient(
            timeout=settings.bedrock_request_timeout_seconds
        )
        self._owns_http_client = http_client is None
        self._max_retries = settings.bedrock_max_retries

    async def converse(self, *, model_id: str, body: dict[str, Any]) -> BedrockResponse:
        request_body = _to_openai_request(
            model_id=model_id, body=body, reasoning_effort=self._reasoning_effort
        )
        request_count = 0
        for attempt in range(self._max_retries + 1):
            request_count += 1
            try:
                response = await self._http.post(
                    _API_URL,
                    json=request_body,
                    headers={"Authorization": f"Bearer {self._api_key}"},
                )
            except (httpx.TimeoutException, httpx.NetworkError) as exc:
                if attempt < self._max_retries:
                    await asyncio.sleep(0.25 * (2**attempt))
                    continue
                raise BedrockFailure(BedrockFailureKind.TEMPORARY) from exc
            failure = _failure_for_response(response)
            if failure is not None:
                if failure is BedrockFailureKind.TEMPORARY and attempt < self._max_retries:
                    await asyncio.sleep(0.25 * (2**attempt))
                    continue
                raise BedrockFailure(failure)
            try:
                payload = response.json()
                translated = _to_bedrock_payload(payload)
            except (AttributeError, KeyError, TypeError, ValueError) as exc:
                raise BedrockFailure(BedrockFailureKind.INVALID_RESPONSE) from exc
            return BedrockResponse(
                payload=translated,
                request_id=str(payload.get("id", "not-provided")),
                request_count=request_count,
            )
        raise BedrockFailure(BedrockFailureKind.TEMPORARY)

    async def close(self) -> None:
        if self._owns_http_client:
            await self._http.aclose()


def _to_openai_request(
    *, model_id: str, body: dict[str, Any], reasoning_effort: str
) -> dict[str, Any]:
    # inferenceConfig.temperature is deliberately not forwarded: reasoning models
    # reject it, and reasoning effort is the supported control instead.
    max_tokens = int(body.get("inferenceConfig", {}).get("maxTokens", 1024))
    request: dict[str, Any] = {
        "model": model_id,
        "store": False,
        "include": ["reasoning.encrypted_content"],
        "reasoning": {"effort": reasoning_effort},
        "max_output_tokens": max_tokens + _REASONING_TOKEN_ALLOWANCE,
        "input": [
            item for message in body.get("messages", []) for item in _to_input_items(message)
        ],
    }
    system_blocks = body.get("system")
    if system_blocks:
        request["instructions"] = "\n\n".join(
            block["text"] for block in system_blocks if isinstance(block.get("text"), str)
        )
    output_schema = (
        body.get("outputConfig", {}).get("textFormat", {}).get("structure", {}).get("jsonSchema")
    )
    if output_schema is not None:
        request["text"] = {
            "format": {
                "type": "json_schema",
                "name": output_schema["name"],
                "strict": True,
                "schema": _strict_schema(json.loads(output_schema["schema"])),
            }
        }
    tools = body.get("toolConfig", {}).get("tools", [])
    if tools:
        request["tools"] = [
            {
                "type": "function",
                "name": tool["toolSpec"]["name"],
                "description": tool["toolSpec"]["description"],
                "strict": True,
                "parameters": _strict_schema(tool["toolSpec"]["inputSchema"]["json"]),
            }
            for tool in tools
        ]
        request["tool_choice"] = "auto"
    return request


def _strict_schema(value: Any) -> Any:
    """Mark every object property required, as OpenAI strict schemas demand."""

    if isinstance(value, list):
        return [_strict_schema(item) for item in value]
    if not isinstance(value, dict):
        return value
    schema = {key: _strict_schema(item) for key, item in value.items()}
    if schema.get("type") == "object" and isinstance(schema.get("properties"), dict):
        schema["required"] = list(schema["properties"])
        schema["additionalProperties"] = False
    return schema


def _to_input_items(message: dict[str, Any]) -> list[dict[str, Any]]:
    """Split one Converse message into ordered Responses API input items."""

    role = message["role"]
    items: list[dict[str, Any]] = []
    parts: list[dict[str, Any]] = []

    def flush() -> None:
        if parts:
            items.append({"role": role, "content": list(parts)})
            parts.clear()

    for block in message["content"]:
        if "text" in block:
            text_type = "output_text" if role == "assistant" else "input_text"
            parts.append({"type": text_type, "text": block["text"]})
        elif "image" in block:
            image = block["image"]
            parts.append(
                {
                    "type": "input_image",
                    "image_url": f"data:image/{image['format']};base64,{image['source']['bytes']}",
                }
            )
        elif "reasoningContent" in block:
            flush()
            items.append(block["reasoningContent"])
        elif "toolUse" in block:
            flush()
            tool_use = block["toolUse"]
            items.append(
                {
                    "type": "function_call",
                    "call_id": tool_use["toolUseId"],
                    "name": tool_use["name"],
                    "arguments": json.dumps(tool_use["input"], ensure_ascii=False),
                }
            )
        elif "toolResult" in block:
            flush()
            tool_result = block["toolResult"]
            items.append(
                {
                    "type": "function_call_output",
                    "call_id": tool_result["toolUseId"],
                    "output": "".join(
                        item["text"]
                        for item in tool_result["content"]
                        if isinstance(item.get("text"), str)
                    ),
                }
            )
        else:
            raise KeyError(f"Unrecognized Converse content block: {sorted(block)}")
    flush()
    return items


def _to_bedrock_payload(payload: dict[str, Any]) -> dict[str, Any]:
    # "incomplete" (token limit, content filter) must never pass as a full answer.
    if payload["status"] != "completed":
        raise ValueError("OPENAI_RESPONSE_NOT_COMPLETED")
    content: list[dict[str, Any]] = []
    final_text: str | None = None
    has_tool_call = False
    for item in payload["output"]:
        item_type = item.get("type")
        if item_type == "reasoning":
            content.append(
                {
                    "reasoningContent": {
                        "type": "reasoning",
                        "id": item["id"],
                        "summary": item.get("summary", []),
                        "encrypted_content": item.get("encrypted_content"),
                    }
                }
            )
        elif item_type == "function_call":
            has_tool_call = True
            content.append(
                {
                    "toolUse": {
                        "toolUseId": item["call_id"],
                        "name": item["name"],
                        "input": json.loads(item["arguments"]),
                    }
                }
            )
        elif item_type == "message":
            if any(part.get("type") == "refusal" for part in item["content"]):
                raise ValueError("OPENAI_RESPONSE_REFUSED")
            # Only the last message is the answer; earlier ones are commentary.
            final_text = "".join(
                part["text"] for part in item["content"] if part.get("type") == "output_text"
            )
    if final_text is not None and not has_tool_call:
        content.append({"text": final_text})
    usage = payload.get("usage") or {}
    input_tokens = int(usage.get("input_tokens", 0) or 0)
    output_tokens = int(usage.get("output_tokens", 0) or 0)
    cached = (usage.get("input_tokens_details") or {}).get("cached_tokens", 0)
    return {
        "output": {"message": {"content": content}},
        "usage": {
            "inputTokens": input_tokens,
            "outputTokens": output_tokens,
            "totalTokens": input_tokens + output_tokens,
            "cacheReadInputTokens": int(cached or 0),
            "cacheWriteInputTokens": 0,
        },
    }


def _failure_for_response(response: httpx.Response) -> BedrockFailureKind | None:
    if response.is_success:
        return None
    if response.status_code == 401:
        return BedrockFailureKind.AUTHENTICATION
    if response.status_code == 403 or _quota_exhausted(response):
        return BedrockFailureKind.ACCESS_DENIED
    if response.status_code in {400, 404}:
        return BedrockFailureKind.CONFIGURATION
    if response.status_code in {408, 409, 429} or response.status_code >= 500:
        return BedrockFailureKind.TEMPORARY
    return BedrockFailureKind.PROVIDER


def _quota_exhausted(response: httpx.Response) -> bool:
    """A spent credit balance is also a 429, but retrying it can never succeed."""

    if response.status_code != 429:
        return False
    try:
        error = response.json().get("error")
    except (AttributeError, ValueError):
        return False
    return isinstance(error, dict) and error.get("code") == "insufficient_quota"
