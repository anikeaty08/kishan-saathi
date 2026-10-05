"""Translation contract tests for the direct-Anthropic Claude transport.

Every assertion here mirrors a real shape produced by
``app/integrations/llm/bedrock_converse.py``, ``bedrock_claude.py``, or
``progression/bedrock_converse.py`` so that this adapter is proven against
the actual request bodies those providers build, not just synthetic ones.
"""

import json
from typing import Any

import httpx
import pytest

from app.core.config import Settings
from app.integrations.anthropic.client import AnthropicDirectClient
from app.integrations.bedrock.client import BedrockFailure, BedrockFailureKind
from app.integrations.bedrock.schema import structured_output_config
from app.integrations.llm.provider import ChatRiskClassification


def _settings() -> Settings:
    return Settings(_env_file=None, anthropic_api_key="sk-ant-test", bedrock_max_retries=0)


@pytest.mark.asyncio
async def test_structured_output_only_forces_the_single_finalize_tool() -> None:
    seen: dict[str, Any] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        assert request.headers["x-api-key"] == "sk-ant-test"
        assert request.headers["anthropic-version"] == "2023-06-01"
        return httpx.Response(
            200,
            json={
                "id": "msg_1",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "call_1",
                        "name": "chat_risk_classification",
                        "input": {"requires_primary_model": True, "reason_code": "routine"},
                    }
                ],
                "usage": {"input_tokens": 10, "output_tokens": 5},
            },
        )

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = AnthropicDirectClient(_settings(), http_client=http)

    body = {
        "messages": [{"role": "user", "content": [{"text": "hello"}]}],
        "system": [{"text": "classify it"}],
        "inferenceConfig": {"maxTokens": 300, "temperature": 0.2},
        "outputConfig": structured_output_config(
            ChatRiskClassification, name="chat_risk_classification"
        ),
    }
    response = await client.converse(model_id="claude-sonnet-4-5-20250929", body=body)

    sent = seen["body"]
    assert sent["model"] == "claude-sonnet-4-5-20250929"
    assert sent["tool_choice"] == {"type": "tool", "name": "chat_risk_classification"}
    assert [tool["name"] for tool in sent["tools"]] == ["chat_risk_classification"]

    content = response.payload["output"]["message"]["content"]
    assert content == [
        {"text": json.dumps({"requires_primary_model": True, "reason_code": "routine"})}
    ]
    assert response.payload["usage"] == {
        "inputTokens": 10,
        "outputTokens": 5,
        "totalTokens": 15,
        "cacheReadInputTokens": 0,
        "cacheWriteInputTokens": 0,
    }
    await http.aclose()


@pytest.mark.asyncio
async def test_structured_output_with_agent_tools_allows_any_tool_choice() -> None:
    seen: dict[str, Any] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "id": "msg_2",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "call_2",
                        "name": "get_plot_current_weather",
                        "input": {},
                    }
                ],
                "usage": {"input_tokens": 1, "output_tokens": 1},
            },
        )

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = AnthropicDirectClient(_settings(), http_client=http)

    body = {
        "messages": [{"role": "user", "content": [{"text": "hello"}]}],
        "system": [{"text": "answer it"}],
        "inferenceConfig": {"maxTokens": 300},
        "outputConfig": structured_output_config(
            ChatRiskClassification, name="chat_risk_classification"
        ),
        "toolConfig": {
            "tools": [
                {
                    "toolSpec": {
                        "name": "get_plot_current_weather",
                        "description": "Current weather.",
                        "strict": True,
                        "inputSchema": {
                            "json": {
                                "type": "object",
                                "properties": {},
                                "required": [],
                                "additionalProperties": False,
                            }
                        },
                    }
                }
            ],
            "toolChoice": {"auto": {}},
        },
    }
    response = await client.converse(model_id="claude-sonnet-4-5-20250929", body=body)

    sent = seen["body"]
    assert sent["tool_choice"] == {"type": "any"}
    assert {tool["name"] for tool in sent["tools"]} == {
        "chat_risk_classification",
        "get_plot_current_weather",
    }

    content = response.payload["output"]["message"]["content"]
    assert content == [
        {"toolUse": {"toolUseId": "call_2", "name": "get_plot_current_weather", "input": {}}}
    ]
    await http.aclose()


@pytest.mark.asyncio
async def test_tool_result_and_image_blocks_round_trip() -> None:
    seen: dict[str, Any] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={"id": "msg_3", "content": [{"type": "text", "text": "ok"}], "usage": {}},
        )

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = AnthropicDirectClient(_settings(), http_client=http)

    image_block = {"image": {"format": "jpeg", "source": {"bytes": "base64data"}}}
    tool_use_block = {"toolUse": {"toolUseId": "call_1", "name": "search", "input": {"q": "x"}}}
    body = {
        "messages": [
            {"role": "user", "content": [{"text": "look"}, image_block]},
            {
                "role": "assistant",
                "content": [tool_use_block],
            },
            {
                "role": "user",
                "content": [
                    {
                        "toolResult": {
                            "toolUseId": "call_1",
                            "content": [{"text": "result text"}],
                            "status": "success",
                        }
                    }
                ],
            },
        ],
        "inferenceConfig": {"maxTokens": 100},
    }
    await client.converse(model_id="claude-sonnet-4-5-20250929", body=body)

    sent = seen["body"]
    assert sent["messages"][0]["content"][1] == {
        "type": "image",
        "source": {"type": "base64", "media_type": "image/jpeg", "data": "base64data"},
    }
    assert sent["messages"][1]["content"][0] == {
        "type": "tool_use",
        "id": "call_1",
        "name": "search",
        "input": {"q": "x"},
    }
    assert sent["messages"][2]["content"][0] == {
        "type": "tool_result",
        "tool_use_id": "call_1",
        "content": "result text",
        "is_error": False,
    }
    await http.aclose()


@pytest.mark.parametrize(
    ("status_code", "kind"),
    [
        (401, BedrockFailureKind.AUTHENTICATION),
        (403, BedrockFailureKind.ACCESS_DENIED),
        (404, BedrockFailureKind.CONFIGURATION),
        (429, BedrockFailureKind.TEMPORARY),
        (500, BedrockFailureKind.TEMPORARY),
    ],
)
@pytest.mark.asyncio
async def test_error_status_codes_map_to_failure_kinds(
    status_code: int, kind: BedrockFailureKind
) -> None:
    http = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _request: httpx.Response(status_code, json={}))
    )
    client = AnthropicDirectClient(_settings(), http_client=http)

    with pytest.raises(BedrockFailure) as raised:
        await client.converse(model_id="claude-sonnet-4-5-20250929", body={"messages": []})

    assert raised.value.kind is kind
    await http.aclose()
