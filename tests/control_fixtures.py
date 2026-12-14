"""Grants confined to a disposable migrated cluster. No DDL on ERP databases."""
import os

import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from reports_fixtures import _profit_runtime, _management_runtime, _treasury_runtime, _fx_runtime, _reports_runtime


@pytest_asyncio.fixture(scope="module")
async def _control_runtime(_reports_runtime):
    from tests.hr.payroll_migrated_evidence_fixtures import require_private_socket
    observer = make_url(os.environ["ERP_TEST_OBSERVER_DATABASE_URL"])
    directory = require_private_socket(_reports_runtime, observer)
    owner = create_async_engine(observer, poolclass=NullPool)
    undo = []
    try:
        async with owner.begin() as conn:
            assert await conn.scalar(text("select current_database()")) == _reports_runtime.database
            assert await conn.scalar(text("show data_directory")) == str(directory / "pg")
            assert not await conn.scalar(text("show listen_addresses"))
            assert await conn.scalar(text("select version_num from alembic_version")) == "p20ctl261214"
            if not await conn.scalar(text("select has_column_privilege('erp_user','accounting_rules','id','UPDATE')")):
                await conn.execute(text("GRANT UPDATE (id) ON public.accounting_rules TO erp_user"))
                undo.append("REVOKE UPDATE (id) ON public.accounting_rules FROM erp_user")
            for table, op in (
                    ("user_company_roles", "UPDATE"), ("stock_balances", "UPDATE"), ("company_vat_policies", "SELECT"),
                    ("counterparty_vat_registrations", "SELECT"),
                    ("documents", "UPDATE"), ("document_lines", "UPDATE"),
                    ("trade_documents", "UPDATE"), ("trade_document_lines", "UPDATE"),
                    ("bank_accounts", "UPDATE"), ("counterparties", "UPDATE"),
                    ("warehouse_transfer_lines", "SELECT"), ("trade_fulfillments", "SELECT")):
                if not await conn.scalar(text("select has_table_privilege('erp_user',:t,:p)"),
                                         {"t": table, "p": op}):
                    await conn.execute(text(f"GRANT {op} ON public.{table} TO erp_user"))
                    undo.append(f"REVOKE {op} ON public.{table} FROM erp_user")
        try:
            yield _reports_runtime
        finally:
            async with owner.begin() as conn:
                for command in reversed(undo):
                    await conn.execute(text(command))
    finally:
        await owner.dispose()


@pytest_asyncio.fixture
async def control_db(_control_runtime):
    engine = create_async_engine(_control_runtime, poolclass=NullPool)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            assert await session.scalar(text("SELECT current_user")) == "erp_user"
            yield session
            await session.rollback()
    finally:
        await engine.dispose()
