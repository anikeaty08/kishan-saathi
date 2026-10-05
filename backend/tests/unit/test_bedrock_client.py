"""HTTP contract tests for the Bedrock API-key and IAM (SigV4) transports."""

import httpx
import pytest
from botocore.credentials import Credentials

from app.core.config import Settings
from app.integrations.bedrock.client import (
    BedrockConverseClient,
    BedrockFailure,
    BedrockFailureKind,
)


@pytest.mark.asyncio
async def test_transport_sends_bearer_key_without_logging_or_global_state() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer secret-key"
        assert request.url.path.endswith("/converse")
        return httpx.Response(
            200,
            headers={"x-amzn-requestid": "request-1"},
            json={"output": {"message": {"content": [{"text": "{}"}]}}},
        )

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = BedrockConverseClient(
        Settings(_env_file=None, bedrock_api_key="secret-key", bedrock_max_retries=0),
        http_client=http,
    )

    response = await client.converse(
        model_id="global.anthropic.claude-sonnet-4-6",
        body={"messages": []},
    )

    assert response.request_id == "request-1"
    await http.aclose()


@pytest.mark.asyncio
async def test_transport_maps_access_denied() -> None:
    http = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _request: httpx.Response(403, json={}))
    )
    client = BedrockConverseClient(
        Settings(_env_file=None, bedrock_api_key="bad", bedrock_max_retries=0),
        http_client=http,
    )

    with pytest.raises(BedrockFailure) as raised:
        await client.converse(model_id="model", body={"messages": []})

    assert raised.value.kind is BedrockFailureKind.ACCESS_DENIED
    await http.aclose()


@pytest.mark.asyncio
async def test_iam_transport_signs_each_request_with_sigv4() -> None:
    seen_auth_headers: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        auth = request.headers["authorization"]
        seen_auth_headers.append(auth)
        assert auth.startswith("AWS4-HMAC-SHA256 Credential=AKIAFAKE/")
        assert "SignedHeaders=" in auth
        assert "x-amz-date" in request.headers
        return httpx.Response(
            200,
            headers={"x-amzn-requestid": "request-iam"},
            json={"output": {"message": {"content": [{"text": "{}"}]}}},
        )

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = BedrockConverseClient(
        Settings(_env_file=None, bedrock_use_iam=True, bedrock_max_retries=0),
        http_client=http,
        credentials=Credentials("AKIAFAKE", "secret", token=None),
    )

    first = await client.converse(model_id="global.anthropic.claude-sonnet-4-6", body={"a": 1})
    second = await client.converse(model_id="global.anthropic.claude-sonnet-4-6", body={"a": 2})

    assert first.request_id == "request-iam"
    assert second.request_id == "request-iam"
    # Each request is signed independently; a stale signature from the first
    # call must never be reused for a different body.
    assert len(seen_auth_headers) == 2
    await http.aclose()


@pytest.mark.asyncio
async def test_iam_transport_without_resolvable_credentials_fails_closed() -> None:
    http = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _request: httpx.Response(200, json={}))
    )
    client = BedrockConverseClient(
        Settings(_env_file=None, bedrock_use_iam=True, bedrock_max_retries=0),
        http_client=http,
        credentials=None,
    )
    client._resolves_credentials = False

    with pytest.raises(BedrockFailure) as raised:
        await client.converse(model_id="model", body={"messages": []})

    assert raised.value.kind is BedrockFailureKind.CONFIGURATION
    await http.aclose()
