"""ElevenLabs failures map to typed, actionable error codes."""

import httpx
import pytest

from app.core.errors import ApplicationError
from app.integrations.audio.elevenlabs import _raise_for_status


def _response(status: int, detail: object) -> httpx.Response:
    return httpx.Response(status, json={"detail": detail})


@pytest.mark.parametrize(
    ("status", "detail"),
    [
        (402, {"code": "paid_plan_required", "status": "payment_required"}),
        (400, {"code": "bad_request", "status": "free_users_not_allowed"}),
    ],
)
def test_plan_limits_are_reported_as_plan_required(status: int, detail: object) -> None:
    with pytest.raises(ApplicationError) as error:
        _raise_for_status(_response(status, detail))
    assert error.value.code == "VOICE_PROVIDER_PLAN_REQUIRED"


def test_other_client_errors_stay_generic() -> None:
    with pytest.raises(ApplicationError) as error:
        _raise_for_status(_response(404, {"status": "voice_not_found"}))
    assert error.value.code == "VOICE_PROVIDER_ERROR"
