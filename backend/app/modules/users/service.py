"""Farmer-profile application use cases."""

from dataclasses import replace
from typing import Protocol

import structlog
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ApplicationError
from app.core.security import AuthContext
from app.integrations.auth.provider import AuthProvider
from app.modules.users.models import FarmerProfile
from app.modules.users.repository import UserRepositoryPort
from app.modules.users.schemas import (
    AreaUnit,
    FarmerProfileResponse,
    FarmerProfileUpdate,
    SupportedLanguage,
)

logger = structlog.get_logger(__name__)


class UserServicePort(Protocol):
    """Use cases exposed to the farmer-profile transport layer."""

    async def get_profile(self, context: AuthContext) -> FarmerProfileResponse: ...

    async def update_profile(
        self,
        context: AuthContext,
        changes: FarmerProfileUpdate,
    ) -> FarmerProfileResponse: ...


class UserService:
    """Provision and update the authenticated farmer's local profile."""

    def __init__(
        self,
        session: AsyncSession,
        repository: UserRepositoryPort,
        auth_provider: AuthProvider,
    ) -> None:
        self._session = session
        self._repository = repository
        self._auth_provider = auth_provider

    async def get_profile(self, context: AuthContext) -> FarmerProfileResponse:
        profile = await self._get_or_create(context)
        return self._response(profile)

    async def update_profile(
        self,
        context: AuthContext,
        changes: FarmerProfileUpdate,
    ) -> FarmerProfileResponse:
        profile = await self._get_or_create(context)
        if "phone_number" in changes.model_fields_set and changes.phone_number is not None:
            owner = await self._repository.get_by_phone_number(changes.phone_number)
            if owner is not None and owner.id != profile.id:
                raise ApplicationError(code="PHONE_NUMBER_IN_USE", status_code=409)
        name_changed = "name" in changes.model_fields_set and changes.name != profile.name
        for field in changes.model_fields_set:
            value = getattr(changes, field)
            if isinstance(value, SupportedLanguage | AreaUnit):
                value = value.value
            setattr(profile, field, value)
        try:
            await self._session.commit()
        except IntegrityError as exc:
            await self._session.rollback()
            raise ApplicationError(code="PHONE_NUMBER_IN_USE", status_code=409) from exc
        await self._session.refresh(profile)
        if name_changed and profile.name:
            # Cognito mirrors the name for other AWS-side consumers; the local profile
            # remains the source of truth, so a Cognito outage must not fail the edit.
            try:
                await self._auth_provider.update_name(context.access_token, profile.name)
            except ApplicationError as exc:
                logger.warning("cognito_name_sync_failed", error_code=exc.code)
        return self._response(profile)

    async def _get_or_create(self, context: AuthContext) -> FarmerProfile:
        subject = context.principal.subject
        profile = await self._repository.get_by_subject(subject)
        if profile is not None:
            return profile

        identity = await self._auth_provider.get_identity(context.access_token)
        if identity.subject != subject:
            raise ApplicationError(code="AUTH_IDENTITY_MISMATCH", status_code=401)

        if identity.phone_number and await self._repository.get_by_phone_number(
            identity.phone_number
        ):
            # Another farmer already owns this number; provision without it instead of failing.
            identity = replace(identity, phone_number=None)
        profile = self._repository.add(identity)
        try:
            await self._session.commit()
        except IntegrityError:
            await self._session.rollback()
            profile = await self._repository.get_by_subject(subject)
            if profile is None:
                raise
        await self._session.refresh(profile)
        return profile

    @staticmethod
    def _response(profile: FarmerProfile) -> FarmerProfileResponse:
        return FarmerProfileResponse(
            id=profile.id,
            email=profile.email,
            email_verified=profile.email_verified,
            name=profile.name,
            phone_number=profile.phone_number,
            preferred_language=(
                SupportedLanguage(profile.preferred_language)
                if profile.preferred_language
                else None
            ),
            area_unit=AreaUnit(profile.area_unit),
            notifications_enabled=profile.notifications_enabled,
            onboarding_complete=bool(profile.name and profile.preferred_language),
            created_at=profile.created_at,
            updated_at=profile.updated_at,
        )
