"""Asynchronous Alembic environment for PostgreSQL migrations."""

from __future__ import annotations

import asyncio
import os
from logging.config import fileConfig

from alembic import context
from sqlalchemy import MetaData, pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# Model metadata is intentionally empty in the scaffold. The persistence task replaces this
# with the application's declarative metadata before the first revision is generated.
target_metadata = MetaData()


def _database_url() -> str:
    """Return the secret-injected async PostgreSQL URL without logging it."""
    database_url = os.environ.get("MONEY_PIPE_DATABASE_URL")
    if database_url is None:
        message = "MONEY_PIPE_DATABASE_URL is required for migrations"
        raise RuntimeError(message)
    if not database_url.startswith("postgresql+asyncpg://"):
        message = "MONEY_PIPE_DATABASE_URL must use postgresql+asyncpg"
        raise RuntimeError(message)
    return database_url


def _configure(connection: Connection | None, *, url: str | None = None) -> None:
    """Configure deterministic, transactional migration behavior."""
    context.configure(
        connection=connection,
        url=url,
        target_metadata=target_metadata,
        compare_server_default=True,
        compare_type=True,
        include_schemas=True,
        literal_binds=connection is None,
        transaction_per_migration=True,
    )


def run_migrations_offline() -> None:
    """Emit SQL without opening a database connection."""
    _configure(None, url=_database_url())
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    """Run migrations inside the synchronous bridge supplied by SQLAlchemy."""
    _configure(connection)
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    """Open one async engine and dispose it after the migration transaction."""
    section = config.get_section(config.config_ini_section) or {}
    section["sqlalchemy.url"] = _database_url()
    connectable = async_engine_from_config(
        section,
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    try:
        async with connectable.connect() as connection:
            await connection.run_sync(do_run_migrations)
    finally:
        await connectable.dispose()


def run_migrations_online() -> None:
    """Run migrations using the async PostgreSQL driver."""
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
