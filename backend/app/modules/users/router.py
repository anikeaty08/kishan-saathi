"""Authenticated farmer-profile HTTP endpoints."""

from typing import Annotated

from fastapi import APIRouter, Depends, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import (
    get_auth_context,
    get_auth_provider,
    get_db_session,
    get_memory_provider,
    get_object_storage,
)
from app.core.security import AuthContext
from app.integrations.auth.provider import AuthProvider
from app.integrations.memory.provider import MemoryProvider
from app.integrations.storage.provider import ObjectStorageProvider
from app.modules.users.deletion import AccountDeletionService
from app.modules.users.dependencies import get_user_service
from app.modules.users.schemas import FarmerProfileResponse, FarmerProfileUpdate
from app.modules.users.service import UserServicePort

router = APIRouter(prefix="/me", tags=["farmer-profile"])


@router.get("", response_model=FarmerProfileResponse)
async def get_my_profile(
    context: Annotated[AuthContext, Depends(get_auth_context)],
    service: Annotated[UserServicePort, Depends(get_user_service)],
) -> FarmerProfileResponse:
    """Get or provision the authenticated farmer's local profile."""

    return await service.get_profile(context)


@router.patch("", response_model=FarmerProfileResponse)
async def update_my_profile(
    changes: FarmerProfileUpdate,
    context: Annotated[AuthContext, Depends(get_auth_context)],
    service: Annotated[UserServicePort, Depends(get_user_service)],
) -> FarmerProfileResponse:
    """Update editable onboarding and profile preferences."""

    return await service.update_profile(context, changes)


@router.delete("", status_code=status.HTTP_204_NO_CONTENT)
async def delete_my_account(
    context: Annotated[AuthContext, Depends(get_auth_context)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    storage: Annotated[ObjectStorageProvider, Depends(get_object_storage)],
    memory: Annotated[MemoryProvider, Depends(get_memory_provider)],
    auth_provider: Annotated[AuthProvider, Depends(get_auth_provider)],
) -> Response:
    """Permanently delete the farmer's account, records, photos, memories and login."""

    await AccountDeletionService(
        session=session, storage=storage, memory=memory, auth_provider=auth_provider
    ).delete_account(context)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
