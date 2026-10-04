"""Tavily web-search adapter for fresh farming information."""

from typing import Any

import httpx

from app.core.config import Settings
from app.core.errors import ApplicationError
from app.integrations.search.provider import WebSearchResult

_SEARCH_URL = "https://api.tavily.com/search"


class TavilySearchProvider:
    """Live web search, scoped to short, farming-relevant queries only."""

    def __init__(self, settings: Settings, *, http_client: httpx.AsyncClient | None = None) -> None:
        self._api_key = settings.tavily_api_key
        self._http = http_client or httpx.AsyncClient(
            timeout=settings.external_request_timeout_seconds
        )
        self._owns_http_client = http_client is None

    async def search(self, query: str, *, max_results: int = 5) -> tuple[WebSearchResult, ...]:
        normalized = query.strip()
        if not normalized:
            raise ApplicationError(code="WEB_SEARCH_QUERY_REQUIRED", status_code=422)
        body = {
            "query": normalized[:400],
            "search_depth": "basic",
            "topic": "general",
            "max_results": max(1, min(max_results, 10)),
            "include_answer": False,
        }
        try:
            response = await self._http.post(
                _SEARCH_URL,
                json=body,
                headers={"Authorization": f"Bearer {self._api_key}"},
            )
        except (httpx.TimeoutException, httpx.NetworkError) as exc:
            raise ApplicationError(
                code="WEB_SEARCH_TEMPORARILY_UNAVAILABLE", status_code=503
            ) from exc
        if response.status_code == 401:
            raise ApplicationError(code="WEB_SEARCH_AUTHENTICATION_FAILED", status_code=503)
        if response.status_code == 429:
            raise ApplicationError(code="WEB_SEARCH_TEMPORARILY_UNAVAILABLE", status_code=503)
        if response.status_code >= 500:
            raise ApplicationError(code="WEB_SEARCH_PROVIDER_ERROR", status_code=502)
        if response.status_code != 200:
            raise ApplicationError(code="WEB_SEARCH_PROVIDER_ERROR", status_code=502)
        try:
            payload = response.json()
        except ValueError as exc:
            raise ApplicationError(code="WEB_SEARCH_INVALID_RESPONSE", status_code=502) from exc
        return self._parse(payload)

    async def close(self) -> None:
        if self._owns_http_client:
            await self._http.aclose()

    @staticmethod
    def _parse(payload: Any) -> tuple[WebSearchResult, ...]:
        if not isinstance(payload, dict):
            raise ApplicationError(code="WEB_SEARCH_INVALID_RESPONSE", status_code=502)
        raw_results = payload.get("results")
        if not isinstance(raw_results, list):
            raise ApplicationError(code="WEB_SEARCH_INVALID_RESPONSE", status_code=502)
        results: list[WebSearchResult] = []
        for item in raw_results:
            if not isinstance(item, dict):
                continue
            url = item.get("url")
            title = item.get("title")
            content = item.get("content")
            if not isinstance(url, str) or not url:
                continue
            results.append(
                WebSearchResult(
                    title=title if isinstance(title, str) and title else url,
                    url=url,
                    snippet=(content if isinstance(content, str) else "")[:600],
                )
            )
        return tuple(results)
