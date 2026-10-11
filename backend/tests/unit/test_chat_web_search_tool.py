"""The web_search tool is offered only when a real provider is configured."""

from uuid import UUID

import pytest

from app.integrations.search.provider import (
    UnavailableWebSearchProvider,
    WebSearchProvider,
    WebSearchResult,
)
from app.modules.chats.service import ChatService

FARMER = UUID("00000000-0000-0000-0000-000000000001")


class FakeWebSearch:
    def __init__(self) -> None:
        self.queries: list[str] = []

    async def search(self, query: str, *, max_results: int = 5) -> tuple[WebSearchResult, ...]:
        self.queries.append(query)
        return (WebSearchResult(title="Result", url="https://example.com", snippet="info"),)

    async def close(self) -> None:
        return None


def _service(web_search: WebSearchProvider) -> ChatService:
    service = ChatService.__new__(ChatService)
    service._web_search = web_search
    service._plot_weather = None  # type: ignore[assignment] # unused without a plot_id
    return service


def test_web_search_tool_is_offered_when_configured() -> None:
    service = _service(FakeWebSearch())

    tools = service._tools(FARMER, None)

    assert [tool.name for tool in tools] == ["web_search", "list_my_farm_records"]
    tool = tools[0]
    assert tool.query_argument_name == "query"
    assert tool.execute_with_query is not None


def test_web_search_tool_is_omitted_when_unavailable() -> None:
    service = _service(UnavailableWebSearchProvider())

    tools = service._tools(FARMER, None)

    assert [tool.name for tool in tools] == ["list_my_farm_records"]


@pytest.mark.asyncio
async def test_web_search_tool_forwards_the_query_and_shapes_results() -> None:
    fake = FakeWebSearch()
    service = _service(fake)
    tool = service._tools(FARMER, None)[0]

    assert tool.execute_with_query is not None
    raw = await tool.execute_with_query("neem oil brinjal pest")

    assert fake.queries == ["neem oil brinjal pest"]
    assert '"url": "https://example.com"' in raw or '"url":"https://example.com"' in raw


@pytest.mark.asyncio
async def test_web_search_tool_turns_provider_failure_into_a_tool_error() -> None:
    class FailingWebSearch:
        async def search(self, query: str, *, max_results: int = 5) -> tuple[WebSearchResult, ...]:
            from app.core.errors import ApplicationError

            raise ApplicationError(code="WEB_SEARCH_TEMPORARILY_UNAVAILABLE", status_code=503)

        async def close(self) -> None:
            return None

    service = _service(FailingWebSearch())
    tool = service._tools(FARMER, None)[0]

    assert tool.execute_with_query is not None
    raw = await tool.execute_with_query("anything")

    assert "WEB_SEARCH_TEMPORARILY_UNAVAILABLE" in raw
