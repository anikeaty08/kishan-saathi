"""Narrow feature ports that keep chat independent from concrete product modules."""

from typing import Any, Literal, Protocol
from uuid import UUID


class PlotWeatherResponse(Protocol):
    provider: str
    is_stale: bool

    def model_dump(self, *, mode: Literal["json"]) -> dict[str, Any]: ...

    def model_dump_json(self) -> str: ...


class PlotWeatherPort(Protocol):
    """Optional owner-authorized weather context available to a plot chat."""

    async def current(self, farmer_id: UUID, plot_id: UUID) -> PlotWeatherResponse: ...

    async def forecast(self, farmer_id: UUID, plot_id: UUID) -> PlotWeatherResponse: ...
