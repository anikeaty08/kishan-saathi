"""Settings must refuse credentials that are still wrapped in a JSON secret object."""

import pytest
from pydantic import ValidationError

from app.core.config import Settings


def test_settings_reject_a_json_wrapped_secret() -> None:
    with pytest.raises(ValidationError, match="MEM0_API_KEY_IS_A_JSON_OBJECT"):
        Settings(_env_file=None, mem0_api_key='{"kishan/mem0-api-key": "m0-x"}')


def test_settings_accept_a_plain_secret() -> None:
    assert Settings(_env_file=None, mem0_api_key="m0-plain").mem0_api_key == "m0-plain"
