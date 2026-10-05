"""Small async transport for Amazon Bedrock's provider-neutral Converse API."""

import asyncio
import json
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol
from urllib.parse import quote

import httpx
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.credentials import Credentials
from botocore.session import get_session

from app.core.config import Settings


class BedrockFailureKind(StrEnum):
    AUTHENTICATION = "authentication"
    ACCESS_DENIED = "access_denied"
    CONFIGURATION = "configuration"
    TEMPORARY = "temporary"
    INVALID_RESPONSE = "invalid_response"
    PROVIDER = "provider"


class BedrockFailure(Exception):
    """Provider-neutral failure that feature adapters map to their own API codes."""

    def __init__(self, kind: BedrockFailureKind) -> None:
        super().__init__(kind.value)
        self.kind = kind


@dataclass(frozen=True, slots=True)
class BedrockResponse:
    payload: dict[str, Any]
    request_id: str
    request_count: int


class ConverseTransport(Protocol):
    """Structural contract every Claude transport in this codebase satisfies.

    ``BedrockConverseClient`` (below) and
    :class:`app.integrations.anthropic.client.AnthropicDirectClient` both
    implement this; every LLM/vision provider accepts either one
    interchangeably, so the same tested orchestration logic (structured
    outputs, the tool loop, retries, safety review) runs unchanged against
    Bedrock or against Claude directly.
    """

    async def converse(self, *, model_id: str, body: dict[str, Any]) -> BedrockResponse: ...

    async def close(self) -> None: ...


class BedrockConverseClient:
    """Call Converse with either a Bedrock API key or signed AWS IAM credentials.

    IAM mode (``bedrock_use_iam=true``) is the production-preferred path on
    AWS: it uses the standard credential chain, so an ECS task role or App
    Runner instance role grants access with no long-lived key stored
    anywhere. Each request is freshly SigV4-signed, since AWS request
    signatures are time- and body-bound and cannot be precomputed.
    """

    def __init__(
        self,
        settings: Settings,
        *,
        http_client: httpx.AsyncClient | None = None,
        credentials: Credentials | None = None,
    ) -> None:
        self._base_url = f"https://bedrock-runtime.{settings.bedrock_region}.amazonaws.com"
        self._region = settings.bedrock_region
        self._use_iam = settings.bedrock_use_iam
        self._bearer_token = (
            None if self._use_iam else settings.bedrock_api_key.get_secret_value()
        )
        self._credentials = credentials
        self._resolves_credentials = self._use_iam and credentials is None
        self._http = http_client or httpx.AsyncClient(
            timeout=settings.bedrock_request_timeout_seconds
        )
        self._owns_http_client = http_client is None
        self._max_retries = settings.bedrock_max_retries

    async def converse(self, *, model_id: str, body: dict[str, Any]) -> BedrockResponse:
        url = f"{self._base_url}/model/{quote(model_id, safe='')}/converse"
        payload = json.dumps(body).encode("utf-8")
        request_count = 0
        for attempt in range(self._max_retries + 1):
            request_count += 1
            try:
                headers = await self._headers(url, payload)
                response = await self._http.post(url, content=payload, headers=headers)
            except (httpx.TimeoutException, httpx.NetworkError) as exc:
                if attempt < self._max_retries:
                    await asyncio.sleep(0.25 * (2**attempt))
                    continue
                raise BedrockFailure(BedrockFailureKind.TEMPORARY) from exc
            failure = self._failure_for_response(response)
            if failure is not None:
                if failure is BedrockFailureKind.TEMPORARY and attempt < self._max_retries:
                    await asyncio.sleep(0.25 * (2**attempt))
                    continue
                raise BedrockFailure(failure)
            try:
                parsed = response.json()
            except ValueError as exc:
                raise BedrockFailure(BedrockFailureKind.INVALID_RESPONSE) from exc
            if not isinstance(parsed, dict):
                raise BedrockFailure(BedrockFailureKind.INVALID_RESPONSE)
            return BedrockResponse(
                payload=parsed,
                request_id=response.headers.get("x-amzn-requestid", "not-provided"),
                request_count=request_count,
            )
        raise BedrockFailure(BedrockFailureKind.TEMPORARY)

    async def close(self) -> None:
        if self._owns_http_client:
            await self._http.aclose()

    async def _headers(self, url: str, payload: bytes) -> dict[str, str]:
        if not self._use_iam:
            return {
                "Authorization": f"Bearer {self._bearer_token}",
                "Content-Type": "application/json",
            }
        # Credential resolution and signing are both synchronous botocore calls
        # (the first may read ECS/App Runner instance-role credentials over
        # HTTP), so they run off the event loop.
        return await asyncio.to_thread(self._sign, url, payload)

    def _sign(self, url: str, payload: bytes) -> dict[str, str]:
        if self._resolves_credentials:
            self._credentials = get_session().get_credentials()
        if self._credentials is None:
            raise BedrockFailure(BedrockFailureKind.CONFIGURATION)
        frozen = self._credentials.get_frozen_credentials()
        request = AWSRequest(
            method="POST",
            url=url,
            data=payload,
            headers={"Content-Type": "application/json"},
        )
        SigV4Auth(frozen, "bedrock", self._region).add_auth(request)
        return dict(request.headers)

    @staticmethod
    def _failure_for_response(response: httpx.Response) -> BedrockFailureKind | None:
        if response.is_success:
            return None
        if response.status_code == 401:
            return BedrockFailureKind.AUTHENTICATION
        if response.status_code == 403:
            return BedrockFailureKind.ACCESS_DENIED
        if response.status_code in {400, 404}:
            return BedrockFailureKind.CONFIGURATION
        if response.status_code in {408, 409, 429} or response.status_code >= 500:
            return BedrockFailureKind.TEMPORARY
        return BedrockFailureKind.PROVIDER
