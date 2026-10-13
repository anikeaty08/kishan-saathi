"""Deleting an account removes every farmer-owned row, photo, memory and login."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, cast
from uuid import UUID

import pytest
from sqlalchemy import event, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.errors import ApplicationError
from app.core.security import AuthContext, AuthenticatedPrincipal
from app.database.base import Base
from app.integrations.auth.provider import AuthProvider
from app.integrations.memory.provider import MemoryProvider
from app.integrations.storage.provider import ObjectStorageProvider
from app.modules.chats.models import ChatMessage, ChatSession
from app.modules.diagnoses.models import DiagnosisCase, DiagnosisImage
from app.modules.farms.models import Crop, Farm, Plot
from app.modules.memories.models import ScopedMemoryFact
from app.modules.users.deletion import AccountDeletionService
from app.modules.users.models import FarmerProfile
from app.modules.voice.calls_models import VoiceCallLog

A = UUID("00000000-0000-0000-0000-0000000000a1")
B = UUID("00000000-0000-0000-0000-0000000000b2")


class _Storage:
    def __init__(self, fail: bool = False) -> None:
        self.deleted: list[str] = []
        self.fail = fail

    async def delete_private(self, *, owner_id: UUID, key: str) -> None:
        if self.fail:
            raise ApplicationError(code="STORAGE_UNAVAILABLE", status_code=503)
        assert owner_id == A
        self.deleted.append(key)


class _Memory:
    def __init__(self) -> None:
        self.deleted: list[str] = []

    async def delete_fact(self, *, memory_id: str) -> None:
        self.deleted.append(memory_id)


class _Auth:
    def __init__(self) -> None:
        self.deleted_tokens: list[str] = []

    async def delete_user(self, access_token: str) -> None:
        self.deleted_tokens.append(access_token)


def _service(
    session: AsyncSession, storage: _Storage, memory: _Memory, auth: _Auth
) -> AccountDeletionService:
    return AccountDeletionService(
        session=session,
        storage=cast(ObjectStorageProvider, storage),
        memory=cast(MemoryProvider, memory),
        auth_provider=cast(AuthProvider, auth),
    )


def _context(subject: str) -> AuthContext:
    return AuthContext(
        principal=AuthenticatedPrincipal(
            subject=subject,
            username=subject,
            expires_at=datetime.now(tz=UTC) + timedelta(minutes=5),
        ),
        access_token=f"token-{subject}",
    )


async def _seed(session: AsyncSession, farmer: UUID, tag: str) -> None:
    session.add(
        FarmerProfile(
            id=farmer,
            cognito_sub=f"sub-{tag}",
            cognito_username=tag,
            email=f"{tag}@example.com",
            phone_number=f"+9198000000{1 if tag == 'a' else 2}",
        )
    )
    await session.flush()
    farm = Farm(farmer_id=farmer, name=f"Farm {tag}")
    session.add(farm)
    await session.flush()
    plot = Plot(
        farmer_id=farmer,
        farm_id=farm.id,
        name=f"Plot {tag}",
        latitude=Decimal("18.5"),
        longitude=Decimal("73.8"),
    )
    session.add(plot)
    await session.flush()
    session.add(Crop(farmer_id=farmer, plot_id=plot.id, name="Tomato", stage="flowering"))
    case = DiagnosisCase(farmer_id=farmer, plot_id=plot.id, title="Leaf", status="completed")
    session.add(case)
    await session.flush()
    session.add(
        DiagnosisImage(
            farmer_id=farmer,
            case_id=case.id,
            object_key=f"diagnoses/{tag}/leaf.jpg",
            size_bytes=10,
            width=300,
            height=300,
            captured_or_uploaded_at=datetime.now(tz=UTC),
            quality_flags=[],
        )
    )
    chat = ChatSession(farmer_id=farmer, scope_type="plot", plot_id=plot.id, title="Chat")
    session.add(chat)
    await session.flush()
    session.add(
        ChatMessage(farmer_id=farmer, chat_id=chat.id, sequence=1, role="user", content="Hi")
    )
    session.add(
        ScopedMemoryFact(
            farmer_id=farmer,
            plot_id=plot.id,
            text="I irrigate by drip",
            normalized_text="i irrigate by drip",
            provider_memory_id=f"mem0-{tag}",
        )
    )
    session.add(
        VoiceCallLog(
            farmer_id=farmer,
            direction="outbound",
            external_conversation_id=f"conv-{tag}",
            phone_number="+919800000001",
        )
    )
    await session.commit()


async def _row_counts(session: AsyncSession, farmer: UUID) -> dict[str, int]:
    counts = {}
    for table in Base.metadata.sorted_tables:
        for column in ("farmer_id", "owner_id"):
            if column in table.c:
                total = await session.scalar(
                    select(func.count()).select_from(table).where(table.c[column] == farmer)
                )
                if total:
                    counts[table.name] = int(total)
    profile = await session.scalar(
        select(func.count()).select_from(FarmerProfile).where(FarmerProfile.id == farmer)
    )
    counts["farmer_profiles"] = int(profile or 0)
    return counts


@pytest.fixture
async def sessions() -> Any:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")

    @event.listens_for(engine.sync_engine, "connect")
    def _enforce_foreign_keys(connection: Any, record: Any) -> None:
        # Without this SQLite ignores RESTRICT, and a wrong deletion order would pass.
        connection.execute("PRAGMA foreign_keys=ON")

    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.mark.asyncio
async def test_deleting_an_account_removes_everything_it_owns_and_nothing_else(
    sessions: Any,
) -> None:
    storage, memory, auth = _Storage(), _Memory(), _Auth()
    async with sessions() as session:
        await _seed(session, A, "a")
        await _seed(session, B, "b")
        before_b = await _row_counts(session, B)

        await _service(session, storage, memory, auth).delete_account(_context("sub-a"))

        assert await _row_counts(session, A) == {"farmer_profiles": 0}
        assert await _row_counts(session, B) == before_b
        call_numbers = await session.scalars(select(VoiceCallLog.phone_number))
        assert "+919800000001" in set(call_numbers)  # only farmer B's log remains
        assert await session.scalar(select(func.count()).select_from(VoiceCallLog)) == 1
    assert storage.deleted == ["diagnoses/a/leaf.jpg"]
    assert memory.deleted == ["mem0-a"]
    assert auth.deleted_tokens == ["token-sub-a"]


@pytest.mark.asyncio
async def test_a_storage_failure_keeps_the_account_so_the_farmer_can_retry(
    sessions: Any,
) -> None:
    auth = _Auth()
    async with sessions() as session:
        await _seed(session, A, "a")
        with pytest.raises(ApplicationError) as error:
            await _service(session, _Storage(fail=True), _Memory(), auth).delete_account(
                _context("sub-a")
            )
        assert error.value.code == "ACCOUNT_DELETION_STORAGE_FAILED"
        assert (await _row_counts(session, A))["farmer_profiles"] == 1
    assert auth.deleted_tokens == []
