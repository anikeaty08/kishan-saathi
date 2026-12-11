"""Alembic environment for asynchronous PostgreSQL migrations."""

import asyncio
from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

from app.core.config import get_settings
from app.database.base import Base
from app.modules.chats import models as chat_models  # noqa: F401
from app.modules.diagnoses import models as diagnosis_models  # noqa: F401
from app.modules.farms import models as farm_models  # noqa: F401
from app.modules.memories import models as memory_models  # noqa: F401
from app.modules.reminders import models as reminder_models  # noqa: F401
from app.modules.reports import models as report_models  # noqa: F401
from app.modules.storage_cleanup import models as storage_cleanup_models  # noqa: F401
from app.modules.usage import models as usage_models  # noqa: F401
from app.modules.users import models as user_models  # noqa: F401
from app.modules.voice import realtime_model  # noqa: F401
from app.modules.weather import models as weather_models  # noqa: F401

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# Alembic stores options in a ConfigParser, where "%" starts interpolation; URL-encoded
# passwords (for example RDS-generated ones) contain "%", so it must be escaped as "%%".
config.set_main_option("sqlalchemy.url", get_settings().database_url.replace("%", "%%"))
target_metadata = Base.metadata


def run_migrations_offline() -> None:
    """Run migrations without creating a database connection."""

    context.configure(
        url=config.get_main_option("sqlalchemy.url"),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    """Configure and execute migrations on an established connection."""

    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    """Create an async engine and bridge Alembic's synchronous migration API."""

    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    asyncio.run(run_async_migrations())
