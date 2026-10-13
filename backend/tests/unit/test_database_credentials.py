"""The database password follows Secrets Manager rotation without a restart."""

import json

from sqlalchemy import create_engine

from app.database.credentials import RotatingSecretPassword, attach_rotating_password


class _Secrets:
    def __init__(self) -> None:
        self.password = "first"
        self.calls = 0

    def fetch(self, secret_id: str) -> str:
        assert secret_id == "rds!db-test"
        self.calls += 1
        return json.dumps({"username": "kishan", "password": self.password})


def test_password_is_cached_then_refetched_after_invalidation() -> None:
    secrets = _Secrets()
    password = RotatingSecretPassword("rds!db-test", fetch=secrets.fetch)

    assert password.get() == "first"
    assert password.get() == "first"
    assert secrets.calls == 1

    secrets.password = "rotated"
    password.invalidate()
    assert password.get() == "rotated"
    assert secrets.calls == 2


def test_password_is_refreshed_when_the_cache_expires() -> None:
    secrets = _Secrets()
    password = RotatingSecretPassword("rds!db-test", fetch=secrets.fetch, ttl_seconds=0)
    password.get()
    secrets.password = "rotated"
    assert password.get() == "rotated"


def test_new_connections_receive_the_current_password() -> None:
    secrets = _Secrets()
    engine = create_engine("sqlite://")
    attach_rotating_password(engine, RotatingSecretPassword("rds!db-test", fetch=secrets.fetch))
    captured: dict[str, object] = {}

    from sqlalchemy import event

    @event.listens_for(engine, "do_connect")
    def _capture(
        dialect: object, record: object, cargs: object, cparams: dict[str, object]
    ) -> None:
        # Record what the rotation listener supplied, then drop it: SQLite has no passwords.
        captured["password"] = cparams.pop("password", None)

    with engine.connect():
        pass
    assert captured["password"] == "first"
