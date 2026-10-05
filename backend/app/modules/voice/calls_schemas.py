"""Telephony API request/response contracts."""

from uuid import UUID

from pydantic import BaseModel, ConfigDict


class StartCallRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    chat_id: UUID | None = None


class StartCallResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    call_id: UUID
    chat_id: UUID
    status: str
