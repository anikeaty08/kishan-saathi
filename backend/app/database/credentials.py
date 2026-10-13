"""Database password that follows Secrets Manager rotation without a restart.

RDS-managed master passwords rotate automatically (every 7 days by default). A
password read once at start-up then breaks every new connection after the next
rotation. This provider reads the current value from Secrets Manager, caches it
briefly, and drops the cache as soon as PostgreSQL rejects it.
"""

import json
import threading
from collections.abc import Callable
from time import monotonic
from typing import Any

from sqlalchemy import event
from sqlalchemy.engine import Engine

_PASSWORD_REJECTED_MARKERS = ("InvalidPasswordError", "password authentication failed")


class RotatingSecretPassword:
    """Thread-safe, briefly cached reader for the `password` field of a JSON secret."""

    def __init__(
        self,
        secret_id: str,
        *,
        fetch: Callable[[str], str],
        ttl_seconds: float = 300.0,
    ) -> None:
        self._secret_id = secret_id
        self._fetch = fetch
        self._ttl = ttl_seconds
        self._lock = threading.Lock()
        self._value: str | None = None
        self._fetched_at = 0.0

    def get(self) -> str:
        with self._lock:
            if self._value is None or monotonic() - self._fetched_at >= self._ttl:
                secret = json.loads(self._fetch(self._secret_id))
                password = secret.get("password") if isinstance(secret, dict) else None
                if not isinstance(password, str) or not password:
                    raise RuntimeError("DATABASE_SECRET_HAS_NO_PASSWORD")
                self._value, self._fetched_at = password, monotonic()
            return self._value

    def invalidate(self) -> None:
        with self._lock:
            self._value = None


def secrets_manager_fetcher(region: str) -> Callable[[str], str]:
    import boto3

    client = boto3.client("secretsmanager", region_name=region)

    def fetch(secret_id: str) -> str:
        return str(client.get_secret_value(SecretId=secret_id)["SecretString"])

    return fetch


def attach_rotating_password(engine: Engine, password: RotatingSecretPassword) -> None:
    """Use the current secret for every new connection; refetch after a rejection."""

    @event.listens_for(engine, "do_connect")
    def _supply_password(
        dialect: Any, connection_record: Any, cargs: Any, cparams: dict[str, Any]
    ) -> None:
        del dialect, connection_record, cargs
        cparams["password"] = password.get()

    @event.listens_for(engine, "handle_error")
    def _forget_rejected_password(context: Any) -> None:
        if any(marker in repr(context.original_exception) for marker in _PASSWORD_REJECTED_MARKERS):
            password.invalidate()
