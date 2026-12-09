import asyncio
from logging.config import fileConfig

from alembic import context
from app.config import settings
from app.database import Base
from app.models import (
    notification,  # noqa: F401
    outbound_delivery,  # noqa: F401
)
from herd_common.schema_init import alembic_config_value, export_db_schema
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

# The revisions read DB_SCHEMA when they load; unset, it is this service's schema
# (issue #1830). A set value is kept.
export_db_schema(settings.db_schema)

config = context.config
# Escaped (issue #1349): Alembic's Config is a ConfigParser, which refuses a bare
# `%` (a percent-encoded character of the URL) and reads `%%` back as `%`.
config.set_main_option("sqlalchemy.url", alembic_config_value(settings.database_url))

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def run_migrations_offline() -> None:
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        include_schemas=True,
        version_table_schema=settings.db_schema,
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        include_schemas=True,
        version_table_schema=settings.db_schema,
    )
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await connectable.dispose()


def run_migrations_online() -> None:
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
