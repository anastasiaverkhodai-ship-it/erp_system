"""Grants confined to a disposable migrated cluster. No DDL on ERP databases."""
import os

import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from management_fixtures import _profit_runtime, _management_runtime


_CREATE = """
    bank_accounts bank_statements bank_statement_lines bank_statement_reconciliations
    bank_statement_reconciliation_active_links cash_desks cash_desk_opening_evidence
    cash_desk_opening_reviews payments
""".split()
_READ = """
    payroll_disbursements payroll_advances payroll_bank_batches payroll_bank_batch_allocations
    payroll_recipient_remittances payroll_insurance_funding payment_settlement_allocations contracts order_vat_advances
""".split()
_LOCK = "bank_accounts bank_statement_lines cash_desks cash_desk_opening_evidence payment_settlement_allocations bank_statement_reconciliations bank_statement_reconciliation_active_links".split()


@pytest_asyncio.fixture(scope="module")
async def _treasury_runtime(_management_runtime):
    from tests.hr.payroll_migrated_evidence_fixtures import require_private_socket
    observer = make_url(os.environ["ERP_TEST_OBSERVER_DATABASE_URL"])
    directory = require_private_socket(_management_runtime, observer)
    owner = create_async_engine(observer, poolclass=NullPool)
    undo = []
    try:
        async with owner.begin() as conn:
            assert await conn.scalar(text("select current_database()")) == _management_runtime.database
            assert await conn.scalar(text("show data_directory")) == str(directory / "pg")
            assert not await conn.scalar(text("show listen_addresses"))
            assert await conn.scalar(text("select version_num from alembic_version")) == "p17cash261214"
            for table in sorted(_CREATE + _READ):
                operations = ["SELECT"]
                if table in _CREATE:
                    operations.append("INSERT")
                if table == "payments":
                    operations.append("UPDATE")
                if table == "bank_statement_reconciliation_active_links":
                    operations.append("DELETE")
                for op in operations:
                    if not await conn.scalar(text("SELECT has_table_privilege('erp_user',:t,:p)"),
                                             {"t": table, "p": op}):
                        await conn.execute(text(f"GRANT {op} ON public.{table} TO erp_user"))
                        undo.append(f"REVOKE {op} ON public.{table} FROM erp_user")
                if table in _LOCK and not await conn.scalar(text(
                        "SELECT has_column_privilege('erp_user',:t,'id','UPDATE')"), {"t": table}):
                    await conn.execute(text(f"GRANT UPDATE (id) ON public.{table} TO erp_user"))
                    undo.append(f"REVOKE UPDATE (id) ON public.{table} FROM erp_user")
                if table in _CREATE:
                    seq = await conn.scalar(text("SELECT pg_get_serial_sequence(:t,'id')"), {"t": table})
                    if seq and not await conn.scalar(text(
                            "SELECT has_sequence_privilege('erp_user',:s,'USAGE')"), {"s": seq}):
                        assert seq == "public." + table + "_id_seq"
                        await conn.execute(text(f"GRANT USAGE ON SEQUENCE {seq} TO erp_user"))
                        undo.append(f"REVOKE USAGE ON SEQUENCE {seq} FROM erp_user")
        try:
            yield _management_runtime
        finally:
            async with owner.begin() as conn:
                for command in reversed(undo):
                    await conn.execute(text(command))
    finally:
        await owner.dispose()


@pytest_asyncio.fixture
async def treasury_db(_treasury_runtime):
    engine = create_async_engine(_treasury_runtime, poolclass=NullPool)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            assert await session.scalar(text("SELECT current_user")) == "erp_user"
            yield session
            await session.rollback()
    finally:
        await engine.dispose()
