"""PostgreSQL 18 CI service contract."""

import os

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

DATABASE_URL = os.environ.get("MONEY_PIPE_DATABASE_URL")
pytestmark = pytest.mark.skipif(
    DATABASE_URL is None,
    reason="controlled PostgreSQL service is not configured",
)


@pytest.mark.integration
@pytest.mark.postgres
async def test_postgresql_18_service_is_reachable() -> None:
    """The CI integration lane must use the declared PostgreSQL major version."""
    assert DATABASE_URL is not None

    engine = create_async_engine(DATABASE_URL, pool_pre_ping=True)
    try:
        async with engine.connect() as connection:
            version = await connection.scalar(text("select version()"))
    finally:
        await engine.dispose()

    assert isinstance(version, str)
    assert version.startswith("PostgreSQL 18.")
