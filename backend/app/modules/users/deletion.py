"""Permanently delete a farmer's account and every record, photo and memory it owns.

Order matters and is chosen so a failure never strands private data:

1. Private photos in object storage. Deletion jobs reference the profile, so they
   cannot outlive it; photos are removed directly, and any failure aborts with the
   account intact so the farmer can retry.
2. Mem0 memories indexed for the farmer (a third-party copy of farmer statements).
3. Every farmer-owned row in one transaction, children before parents, including
   call logs that would otherwise keep the phone number after the profile is gone.
4. The Cognito login. If only this fails, the data is already gone and a retry
   (which re-provisions an empty profile) finishes the job.
"""

from uuid import UUID

import structlog
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ApplicationError
from app.core.security import AuthContext
from app.database.base import Base
from app.integrations.auth.provider import AuthProvider
from app.integrations.memory.provider import MemoryProvider
from app.integrations.storage.provider import ObjectStorageProvider
from app.modules.diagnoses.models import DiagnosisImage
from app.modules.farms.models import ActivityPhoto
from app.modules.memories.models import ScopedMemoryFact
from app.modules.reports.models import DiagnosisReportImage
from app.modules.storage_cleanup.models import ObjectDeletionJob
from app.modules.users.models import FarmerProfile

logger = structlog.get_logger(__name__)

_OWNER_COLUMNS = ("farmer_id", "owner_id")


class AccountDeletionService:
    def __init__(
        self,
        *,
        session: AsyncSession,
        storage: ObjectStorageProvider,
        memory: MemoryProvider,
        auth_provider: AuthProvider,
    ) -> None:
        self._session = session
        self._storage = storage
        self._memory = memory
        self._auth = auth_provider

    async def delete_account(self, context: AuthContext) -> None:
        profile = await self._session.scalar(
            select(FarmerProfile).where(FarmerProfile.cognito_sub == context.principal.subject)
        )
        if profile is not None:
            await self._delete_photos(profile.id)
            await self._delete_memories(profile.id)
            await self._delete_rows(profile.id)
        try:
            await self._auth.delete_user(context.access_token)
        except ApplicationError as exc:
            logger.warning("account_deletion.login_not_deleted", error_code=exc.code)
            raise ApplicationError(code="ACCOUNT_LOGIN_DELETION_FAILED", status_code=503) from exc
        logger.info("account_deletion.completed")

    async def _delete_photos(self, farmer_id: UUID) -> None:
        keys: set[str] = set()
        for column, owner in (
            (DiagnosisImage.object_key, DiagnosisImage.farmer_id),
            (ActivityPhoto.object_key, ActivityPhoto.farmer_id),
            (DiagnosisReportImage.object_key, DiagnosisReportImage.farmer_id),
            (ObjectDeletionJob.object_key, ObjectDeletionJob.owner_id),
        ):
            keys.update(
                key for key in await self._session.scalars(select(column).where(owner == farmer_id))
            )
        for key in sorted(keys):
            try:
                await self._storage.delete_private(owner_id=farmer_id, key=key)
            except ApplicationError as exc:
                logger.warning("account_deletion.photo_not_deleted", error_code=exc.code)
                raise ApplicationError(
                    code="ACCOUNT_DELETION_STORAGE_FAILED", status_code=503
                ) from exc

    async def _delete_memories(self, farmer_id: UUID) -> None:
        memory_ids = await self._session.scalars(
            select(ScopedMemoryFact.provider_memory_id).where(
                ScopedMemoryFact.farmer_id == farmer_id,
                ScopedMemoryFact.provider_memory_id.is_not(None),
            )
        )
        for memory_id in memory_ids:
            if memory_id is None:
                continue
            try:
                await self._memory.delete_fact(memory_id=memory_id)
            except ApplicationError as exc:
                logger.warning("account_deletion.memory_not_deleted", error_code=exc.code)
                raise ApplicationError(
                    code="ACCOUNT_DELETION_MEMORY_FAILED", status_code=503
                ) from exc

    async def _delete_rows(self, farmer_id: UUID) -> None:
        # sorted_tables lists parents before children; reversed, every child row goes
        # before the row it references, which RESTRICT foreign keys require.
        for table in reversed(Base.metadata.sorted_tables):
            if table.name == FarmerProfile.__tablename__:
                continue
            for column_name in _OWNER_COLUMNS:
                if column_name in table.c:
                    await self._session.execute(
                        delete(table).where(table.c[column_name] == farmer_id)
                    )
        await self._session.execute(delete(FarmerProfile).where(FarmerProfile.id == farmer_id))
        await self._session.commit()
