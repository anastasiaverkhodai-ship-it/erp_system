"""Grants confined to a disposable migrated cluster. No DDL on ERP databases."""
import os

import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from control_fixtures import (_profit_runtime, _management_runtime, _treasury_runtime, _fx_runtime,
                              _reports_runtime, _control_runtime)


@pytest_asyncio.fixture(scope="module")
async def _exchange_runtime(_control_runtime):
    from tests.hr.payroll_migrated_evidence_fixtures import require_private_socket
    observer = make_url(os.environ["ERP_TEST_OBSERVER_DATABASE_URL"])
    directory = require_private_socket(_control_runtime, observer)
    owner = create_async_engine(observer, poolclass=NullPool)
    undo = []
    try:
        async with owner.begin() as conn:
            assert await conn.scalar(text("select current_database()")) == _control_runtime.database
            assert await conn.scalar(text("show data_directory")) == str(directory / "pg")
            assert not await conn.scalar(text("show listen_addresses"))
            assert await conn.scalar(text("select version_num from alembic_version")) == "p21ex261214"
            if not await conn.scalar(text("select has_column_privilege('erp_user','bank_accounts','id','UPDATE')")):
                await conn.execute(text("GRANT UPDATE (id) ON public.bank_accounts TO erp_user"))
                undo.append("REVOKE UPDATE (id) ON public.bank_accounts FROM erp_user")
        try:
            yield _control_runtime
        finally:
            async with owner.begin() as conn:
                for command in reversed(undo):
                    await conn.execute(text(command))
    finally:
        await owner.dispose()


@pytest_asyncio.fixture
async def exchange_db(_exchange_runtime):
    engine = create_async_engine(_exchange_runtime, poolclass=NullPool)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            assert await session.scalar(text("SELECT current_user")) == "erp_user"
            yield session
            await session.rollback()
    finally:
        await engine.dispose()
