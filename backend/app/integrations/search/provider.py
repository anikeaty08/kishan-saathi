"""Typed web-search provider contract."""

from dataclasses import dataclass
from typing import Protocol

from app.core.errors import ApplicationError


@dataclass(frozen=True, slots=True)
class WebSearchResult:
    title: str
    url: str
    snippet: str


class WebSearchProvider(Protocol):
    async def search(self, query: str, *, max_results: int = 5) -> tuple[WebSearchResult, ...]: ...

    async def close(self) -> None: ...


class UnavailableWebSearchProvider:
    async def search(self, query: str, *, max_results: int = 5) -> tuple[WebSearchResult, ...]:
        del query, max_results
        raise ApplicationError(code="WEB_SEARCH_NOT_CONFIGURED", status_code=503)

    async def close(self) -> None:
        return None
