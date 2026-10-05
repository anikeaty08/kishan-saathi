"""Direct Anthropic Messages API transport.

Implements :class:`app.integrations.bedrock.client.ConverseTransport`, so
every existing Claude-calling provider (chat, leaf-vision diagnosis,
progression comparison) works completely unchanged against this instead of
Bedrock — useful whenever Bedrock access or billing is blocked, slow to
provision, or simply not wanted. The orchestration logic (structured
outputs, the tool loop, retries, safety review) is identical either way;
only the wire format differs, and that translation lives entirely here.

Bedrock's Converse API has no direct Anthropic equivalent for "guaranteed
JSON matching a schema" outside of tool calling, so a structured-output
request is translated into a forced tool call: the target schema becomes
one tool, and when agent tools are also present, ``tool_choice`` is "any"
(call some tool, not necessarily that one) so the model can still choose an
agent tool first, exactly like Bedrock's hybrid tool-or-final-answer turn.
"""

import asyncio
import json
from dataclasses import dataclass
from typing import Any

import httpx

from app.core.config import Settings
from app.integrations.bedrock.client import BedrockFailure, BedrockFailureKind, BedrockResponse

_API_URL = "https://api.anthropic.com/v1/messages"
_API_VERSION = "2023-06-01"


@dataclass(frozen=True, slots=True)
class _StructuredOutputSpec:
    name: str
    schema: dict[str, Any]


class AnthropicDirectClient:
    """Call Claude directly, translating to/from Bedrock's Converse shape."""

    def __init__(self, settings: Settings, *, http_client: httpx.AsyncClient | None = None) -> None:
        self._api_key = settings.anthropic_api_key.get_secret_value()
        self._http = http_client or httpx.AsyncClient(
            timeout=settings.bedrock_request_timeout_seconds
        )
        self._owns_http_client = http_client is None
        self._max_retries = settings.bedrock_max_retries

    async def converse(self, *, model_id: str, body: dict[str, Any]) -> BedrockResponse:
        structured_output = _structured_output_spec(body)
        anthropic_body = _to_anthropic_request(
            model_id=model_id, body=body, structured_output=structured_output
        )
        request_count = 0
        for attempt in range(self._max_retries + 1):
            request_count += 1
            try:
                response = await self._http.post(
                    _API_URL,
                    json=anthropic_body,
                    headers={
                        "x-api-key": self._api_key,
                        "anthropic-version": _API_VERSION,
                        "content-type": "application/json",
                    },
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
            except ValueError as exc:
                raise BedrockFailure(BedrockFailureKind.INVALID_RESPONSE) from exc
            if not isinstance(payload, dict):
                raise BedrockFailure(BedrockFailureKind.INVALID_RESPONSE)
            finalize_name = structured_output.name if structured_output else None
            try:
                translated = _to_bedrock_payload(payload, finalize_tool_name=finalize_name)
            except (KeyError, TypeError) as exc:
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


def _structured_output_spec(body: dict[str, Any]) -> _StructuredOutputSpec | None:
    try:
        schema_block = body["outputConfig"]["textFormat"]["structure"]["jsonSchema"]
    except (KeyError, TypeError):
        return None
    schema = json.loads(schema_block["schema"])
    return _StructuredOutputSpec(name=schema_block["name"], schema=schema)


def _to_anthropic_request(
    *,
    model_id: str,
    body: dict[str, Any],
    structured_output: _StructuredOutputSpec | None,
) -> dict[str, Any]:
    inference_config = body.get("inferenceConfig", {})
    anthropic_body: dict[str, Any] = {
        "model": model_id,
        "max_tokens": inference_config.get("maxTokens", 1024),
        "messages": [_to_anthropic_message(message) for message in body.get("messages", [])],
    }
    if "temperature" in inference_config:
        anthropic_body["temperature"] = inference_config["temperature"]
    system_blocks = body.get("system")
    if system_blocks:
        anthropic_body["system"] = "\n\n".join(
            block["text"] for block in system_blocks if isinstance(block.get("text"), str)
        )

    agent_tools = [
        {
            "name": tool["toolSpec"]["name"],
            "description": tool["toolSpec"]["description"],
            "input_schema": tool["toolSpec"]["inputSchema"]["json"],
        }
        for tool in body.get("toolConfig", {}).get("tools", [])
    ]
    if structured_output is not None:
        finalize_tool = {
            "name": structured_output.name,
            "description": f"Submit the final {structured_output.name.replace('_', ' ')}.",
            "input_schema": structured_output.schema,
        }
        tools = [finalize_tool, *agent_tools]
        # With agent tools also present, "any" lets the model choose one of
        # them first rather than forcing the final answer immediately —
        # mirroring Bedrock's hybrid tool-or-final-answer turn. With no agent
        # tools, force the finalize tool directly: there is nothing else to
        # call, and "any" would be equivalent but less explicit.
        anthropic_body["tools"] = tools
        anthropic_body["tool_choice"] = (
            {"type": "any"} if agent_tools else {"type": "tool", "name": structured_output.name}
        )
    elif agent_tools:
        anthropic_body["tools"] = agent_tools
        anthropic_body["tool_choice"] = {"type": "auto"}
    return anthropic_body


def _to_anthropic_message(message: dict[str, Any]) -> dict[str, Any]:
    return {
        "role": message["role"],
        "content": [_to_anthropic_block(block) for block in message["content"]],
    }


def _to_anthropic_block(block: dict[str, Any]) -> dict[str, Any]:
    if "text" in block:
        return {"type": "text", "text": block["text"]}
    if "image" in block:
        image = block["image"]
        return {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": f"image/{image['format']}",
                "data": image["source"]["bytes"],
            },
        }
    if "toolUse" in block:
        tool_use = block["toolUse"]
        return {
            "type": "tool_use",
            "id": tool_use["toolUseId"],
            "name": tool_use["name"],
            "input": tool_use["input"],
        }
    if "toolResult" in block:
        tool_result = block["toolResult"]
        text = "".join(
            item["text"] for item in tool_result["content"] if isinstance(item.get("text"), str)
        )
        return {
            "type": "tool_result",
            "tool_use_id": tool_result["toolUseId"],
            "content": text,
            "is_error": tool_result.get("status") != "success",
        }
    raise KeyError(f"Unrecognized Converse content block: {sorted(block)}")


def _to_bedrock_payload(
    payload: dict[str, Any], *, finalize_tool_name: str | None
) -> dict[str, Any]:
    content = payload["content"]
    translated_content: list[dict[str, Any]] = []
    for block in content:
        block_type = block.get("type")
        if block_type == "text":
            translated_content.append({"text": block["text"]})
        elif block_type == "tool_use":
            if block["name"] == finalize_tool_name:
                translated_content.append({"text": json.dumps(block["input"])})
            else:
                translated_content.append(
                    {
                        "toolUse": {
                            "toolUseId": block["id"],
                            "name": block["name"],
                            "input": block["input"],
                        }
                    }
                )
    usage = payload.get("usage", {})
    input_tokens = int(usage.get("input_tokens", 0) or 0)
    output_tokens = int(usage.get("output_tokens", 0) or 0)
    return {
        "output": {"message": {"content": translated_content}},
        "usage": {
            "inputTokens": input_tokens,
            "outputTokens": output_tokens,
            "totalTokens": input_tokens + output_tokens,
            "cacheReadInputTokens": int(usage.get("cache_read_input_tokens", 0) or 0),
            "cacheWriteInputTokens": int(usage.get("cache_creation_input_tokens", 0) or 0),
        },
    }


def _failure_for_response(response: httpx.Response) -> BedrockFailureKind | None:
    if response.is_success:
        return None
    if response.status_code == 401:
        return BedrockFailureKind.AUTHENTICATION
    if response.status_code == 403:
        return BedrockFailureKind.ACCESS_DENIED
    if response.status_code in {400, 404}:
        return BedrockFailureKind.CONFIGURATION
    if response.status_code in {408, 409, 413, 429, 529} or response.status_code >= 500:
        return BedrockFailureKind.TEMPORARY
    return BedrockFailureKind.PROVIDER
