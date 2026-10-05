"""Typed contract for two-way telephone calling."""

from typing import Any, Protocol

from app.core.errors import ApplicationError


class CallingProvider(Protocol):
    async def start_outbound_call(
        self, *, to_number: str, custom_llm_extra_body: dict[str, str]
    ) -> str: ...

    def verify_post_call_webhook(
        self, *, raw_body: bytes, signature_header: str
    ) -> dict[str, Any]: ...

    async def close(self) -> None: ...


class UnavailableCallingProvider:
    async def start_outbound_call(
        self, *, to_number: str, custom_llm_extra_body: dict[str, str]
    ) -> str:
        del to_number, custom_llm_extra_body
        raise ApplicationError(code="VOICE_CALL_PROVIDER_NOT_CONFIGURED", status_code=503)

    def verify_post_call_webhook(
        self, *, raw_body: bytes, signature_header: str
    ) -> dict[str, Any]:
        del raw_body, signature_header
        raise ApplicationError(code="VOICE_CALL_PROVIDER_NOT_CONFIGURED", status_code=503)

    async def close(self) -> None:
        return None
