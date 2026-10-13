"""Integration tests for farmer-profile persistence and service behavior."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.security import AuthContext, AuthenticatedPrincipal, ExternalIdentity
from app.database.base import Base
from app.integrations.auth.provider import AuthProvider
from app.modules.users.repository import SqlAlchemyUserRepository
from app.modules.users.schemas import FarmerProfileUpdate, SupportedLanguage
from app.modules.users.service import UserService


class FakeAuthProvider(AuthProvider):
    """Return one canonical Cognito identity and count provider lookups."""

    def __init__(self) -> None:
        self.identity_requests = 0
        self.name_updates: list[str] = []
        self.fail_name_update = False

    async def verify_access_token(self, access_token: str) -> AuthenticatedPrincipal:
        raise AssertionError(access_token)

    async def get_identity(self, access_token: str) -> ExternalIdentity:
        assert access_token == "valid-access-token"
        self.identity_requests += 1
        return ExternalIdentity(
            subject="farmer-sub",
            username="farmer@example.com",
            email="farmer@example.com",
            email_verified=True,
            name="Nikhil",
        )

    async def update_name(self, access_token: str, name: str) -> None:
        assert access_token == "valid-access-token"
        if self.fail_name_update:
            from app.core.errors import ApplicationError

            raise ApplicationError(code="AUTH_PROVIDER_UNAVAILABLE", status_code=503)
        self.name_updates.append(name)

    async def delete_user(self, access_token: str) -> None:
        del access_token

    async def close(self) -> None:
        return None


@pytest.mark.asyncio
async def test_profile_is_provisioned_once_and_updated() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)

    sessions = async_sessionmaker(engine, expire_on_commit=False)
    provider = FakeAuthProvider()
    context = AuthContext(
        principal=AuthenticatedPrincipal(
            subject="farmer-sub",
            username="farmer@example.com",
            expires_at=datetime.now(tz=UTC) + timedelta(minutes=5),
        ),
        access_token="valid-access-token",
    )

    try:
        async with sessions() as session:
            service = UserService(session, SqlAlchemyUserRepository(session), provider)
            initial = await service.get_profile(context)
            updated = await service.update_profile(
                context,
                FarmerProfileUpdate(
                    name="Nikhil",
                    preferred_language=SupportedLanguage.HINDI,
                    notifications_enabled=True,
                ),
            )
            loaded_again = await service.get_profile(context)
    finally:
        await engine.dispose()

    assert initial.email == "farmer@example.com"
    assert initial.name == "Nikhil"
    assert initial.onboarding_complete is False
    assert updated.name == "Nikhil"
    assert updated.preferred_language is SupportedLanguage.HINDI
    assert updated.notifications_enabled is True
    assert updated.onboarding_complete is True
    assert loaded_again.id == initial.id
    assert provider.identity_requests == 1


def _context(subject: str = "farmer-sub") -> AuthContext:
    return AuthContext(
        principal=AuthenticatedPrincipal(
            subject=subject,
            username="farmer@example.com",
            expires_at=datetime.now(tz=UTC) + timedelta(minutes=5),
        ),
        access_token="valid-access-token",
    )


@pytest.mark.asyncio
async def test_phone_number_is_saved_cleared_and_name_synced_to_cognito() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    provider = FakeAuthProvider()
    try:
        async with sessions() as session:
            service = UserService(session, SqlAlchemyUserRepository(session), provider)
            saved = await service.update_profile(
                _context(), FarmerProfileUpdate(phone_number="+919812345678", name="Ramesh")
            )
            assert saved.phone_number == "+919812345678"
            assert provider.name_updates == ["Ramesh"]

            provider.fail_name_update = True
            renamed = await service.update_profile(_context(), FarmerProfileUpdate(name="Suresh"))
            assert renamed.name == "Suresh"

            cleared = await service.update_profile(
                _context(), FarmerProfileUpdate.model_validate({"phone_number": None})
            )
            assert cleared.phone_number is None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_phone_number_owned_by_another_farmer_is_rejected() -> None:
    from app.core.errors import ApplicationError
    from app.modules.users.models import FarmerProfile

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with sessions() as session:
            session.add(
                FarmerProfile(
                    cognito_sub="other-sub",
                    cognito_username="other",
                    email="other@example.com",
                    phone_number="+919812345678",
                )
            )
            await session.commit()
            service = UserService(session, SqlAlchemyUserRepository(session), FakeAuthProvider())
            with pytest.raises(ApplicationError) as error:
                await service.update_profile(
                    _context(), FarmerProfileUpdate(phone_number="+919812345678")
                )
            assert error.value.code == "PHONE_NUMBER_IN_USE"
    finally:
        await engine.dispose()


@pytest.mark.parametrize("value", ["9812345678", "+0123456789", "+91 98123", "+1234567"])
def test_phone_number_must_be_e164(value: str) -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        FarmerProfileUpdate(phone_number=value)
