"""Translation contract tests for the direct OpenAI Responses API transport."""

import json
from typing import Any

import httpx
import pytest

from app.core.config import Settings
from app.core.container import build_llm_provider
from app.integrations.bedrock.client import BedrockFailure, BedrockFailureKind
from app.integrations.bedrock.schema import structured_output_config
from app.integrations.llm.bedrock_converse import BedrockConverseProvider
from app.integrations.llm.provider import ChatRiskClassification
from app.integrations.openai.client import OpenAIDirectClient

_MODEL = "gpt-5.6-luna"
_TEXT_OUTPUT = [{"type": "message", "content": [{"type": "output_text", "text": "{}"}]}]


def _settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "_env_file": None,
        "openai_api_key": "sk-test",
        "bedrock_max_retries": 0,
        **overrides,
    }
    return Settings(**values)


def _client(
    payload: dict[str, Any], seen: list[dict[str, Any]], status_code: int = 200
) -> OpenAIDirectClient:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer sk-test"
        seen.append(json.loads(request.content))
        return httpx.Response(status_code, json=payload)

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return OpenAIDirectClient(_settings(), http_client=http)


@pytest.mark.asyncio
async def test_structured_output_is_strict_unstored_and_drops_temperature() -> None:
    seen: list[dict[str, Any]] = []
    client = _client(
        {
            "id": "resp_1",
            "status": "completed",
            "output": _TEXT_OUTPUT,
            "usage": {
                "input_tokens": 10,
                "output_tokens": 5,
                "input_tokens_details": {"cached_tokens": 4},
            },
        },
        seen,
    )
    response = await client.converse(
        model_id=_MODEL,
        body={
            "messages": [{"role": "user", "content": [{"text": "hello"}]}],
            "system": [{"text": "classify it"}],
            "inferenceConfig": {"maxTokens": 300, "temperature": 0.2},
            "outputConfig": structured_output_config(
                ChatRiskClassification, name="chat_risk_classification"
            ),
        },
    )

    sent = seen[0]
    assert sent["model"] == _MODEL
    assert sent["store"] is False
    assert sent["instructions"] == "classify it"
    assert "temperature" not in sent
    assert sent["max_output_tokens"] > 300
    output_format = sent["text"]["format"]
    assert output_format["strict"] is True
    # is_agricultural has a default, so Pydantic alone would leave it optional.
    assert set(output_format["schema"]["required"]) == {
        "requires_primary_model",
        "is_agricultural",
        "reason_code",
    }
    assert response.request_id == "resp_1"
    assert response.payload["output"]["message"]["content"] == [{"text": "{}"}]
    assert response.payload["usage"]["totalTokens"] == 15
    assert response.payload["usage"]["cacheReadInputTokens"] == 4


@pytest.mark.asyncio
async def test_tool_call_and_reasoning_round_trip() -> None:
    seen: list[dict[str, Any]] = []
    reasoning = {"type": "reasoning", "id": "rs_1", "summary": [], "encrypted_content": "opaque"}
    client = _client(
        {
            "id": "resp_2",
            "status": "completed",
            "output": [
                reasoning,
                {
                    "type": "function_call",
                    "call_id": "call_1",
                    "name": "web_search",
                    "arguments": '{"query": "blight"}',
                },
            ],
        },
        seen,
    )
    user = {
        "role": "user",
        "content": [
            {"text": "look"},
            {"image": {"format": "jpeg", "source": {"bytes": "YWJj"}}},
        ],
    }
    first = await client.converse(model_id=_MODEL, body={"messages": [user]})
    content = first.payload["output"]["message"]["content"]
    assert content[1] == {
        "toolUse": {"toolUseId": "call_1", "name": "web_search", "input": {"query": "blight"}}
    }

    tool_result = {
        "toolResult": {"toolUseId": "call_1", "content": [{"text": "ok"}], "status": "success"}
    }
    await client.converse(
        model_id=_MODEL,
        body={
            "messages": [
                user,
                {"role": "assistant", "content": content},
                {"role": "user", "content": [tool_result]},
            ]
        },
    )

    items = seen[1]["input"]
    assert items[0]["content"][1] == {
        "type": "input_image",
        "image_url": "data:image/jpeg;base64,YWJj",
    }
    assert items[1] == reasoning
    assert items[2]["type"] == "function_call"
    assert items[3] == {"type": "function_call_output", "call_id": "call_1", "output": "ok"}


@pytest.mark.parametrize(
    "payload",
    [
        {"status": "incomplete", "output": _TEXT_OUTPUT},
        {
            "status": "completed",
            "output": [{"type": "message", "content": [{"type": "refusal", "refusal": "no"}]}],
        },
        {"status": "completed"},
        {},
    ],
)
@pytest.mark.asyncio
async def test_unfinished_refused_or_malformed_output_is_rejected(payload: dict[str, Any]) -> None:
    with pytest.raises(BedrockFailure) as raised:
        await _client(payload, []).converse(model_id=_MODEL, body={"messages": []})
    assert raised.value.kind is BedrockFailureKind.INVALID_RESPONSE


@pytest.mark.parametrize(
    ("status_code", "payload", "kind"),
    [
        (401, {}, BedrockFailureKind.AUTHENTICATION),
        (403, {}, BedrockFailureKind.ACCESS_DENIED),
        (400, {}, BedrockFailureKind.CONFIGURATION),
        (404, {}, BedrockFailureKind.CONFIGURATION),
        (429, {}, BedrockFailureKind.TEMPORARY),
        (429, {"error": {"code": "insufficient_quota"}}, BedrockFailureKind.ACCESS_DENIED),
        (500, {}, BedrockFailureKind.TEMPORARY),
    ],
)
@pytest.mark.asyncio
async def test_error_status_codes_map_to_failure_kinds(
    status_code: int, payload: dict[str, Any], kind: BedrockFailureKind
) -> None:
    with pytest.raises(BedrockFailure) as raised:
        await _client(payload, [], status_code).converse(model_id=_MODEL, body={"messages": []})
    assert raised.value.kind is kind


@pytest.mark.asyncio
async def test_openai_is_preferred_over_claude_when_configured() -> None:
    settings = _settings(anthropic_api_key="sk-ant-test", bedrock_api_key="bedrock-test")
    assert settings.effective_llm_model_id == _MODEL
    provider = build_llm_provider(settings)
    assert isinstance(provider, BedrockConverseProvider)
    assert isinstance(provider._client, OpenAIDirectClient)
    await provider.close()


def test_claude_stays_selected_without_an_openai_key() -> None:
    settings = _settings(openai_api_key="", anthropic_api_key="sk-ant-test")
    assert not settings.openai_configured
    assert settings.effective_llm_model_id == settings.anthropic_model_id
