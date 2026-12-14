"""Use the existing isolated management role. No grants on the budget table."""
from pathlib import Path

import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from management_fixtures import _profit_runtime, _management_runtime


@pytest_asyncio.fixture(scope="module")
async def _budget_runtime(_management_runtime):
    engine = create_async_engine(_management_runtime, poolclass=NullPool)
    try:
        async with engine.connect() as conn:
            assert await conn.scalar(text("select current_user")) == "erp_user"
            assert not await conn.scalar(text("show listen_addresses"))
            script = Path(__file__).resolve().parents[1] / "scripts/check_budget_access.sql"
            assert not (await conn.execute(text(script.read_text()))).all()
        yield engine
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def budget_db(_budget_runtime):
    async with AsyncSession(_budget_runtime, expire_on_commit=False) as session:
        yield session
        await session.rollback()
