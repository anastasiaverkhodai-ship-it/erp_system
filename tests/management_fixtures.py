"""Additional source data only in the isolated, socket-only regression database."""
import os

import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from profit_tax_fixtures import _profit_runtime


_CREATE = """
    departments tax_calculations tax_recognition_events products warehouses counterparties documents document_lines accounting_rules
    accounting_rule_lines inventory_cost_entries trade_documents trade_document_lines
    trade_fulfillments trade_fulfillment_lines invoice_fulfillment_allocations sales_recognition_events
    trade_return_events sales_return_recognition_events sales_return_cost_restoration_events
""".split()
_READ = "trade_value_correction_events purchase_value_correction_fifo_impact_events purchase_value_correction_ma_replay_events".split()


@pytest_asyncio.fixture(scope="module")
async def _management_runtime(_profit_runtime):
    from tests.hr.payroll_migrated_evidence_fixtures import require_private_socket
    observer = make_url(os.environ["ERP_TEST_OBSERVER_DATABASE_URL"])
    directory = require_private_socket(_profit_runtime, observer)
    owner = create_async_engine(observer, poolclass=NullPool)
    undo = []
    try:
        async with owner.begin() as conn:
            assert await conn.scalar(text("select current_database()")) == _profit_runtime.database
            assert await conn.scalar(text("show data_directory")) == str(directory / "pg")
            assert not await conn.scalar(text("show listen_addresses"))
            for table in sorted(_CREATE + _READ):
                for op in (["SELECT", "INSERT"] if table in _CREATE else ["SELECT"]):
                    if not await conn.scalar(text("SELECT has_table_privilege('erp_user',:t,:p)"),
                                             {"t": table, "p": op}):
                        await conn.execute(text(f"GRANT {op} ON public.{table} TO erp_user"))
                        undo.append(f"REVOKE {op} ON public.{table} FROM erp_user")
                if table in _CREATE:
                    seq = await conn.scalar(text("SELECT pg_get_serial_sequence(:t,'id')"), {"t": table})
                    if seq and not await conn.scalar(text(
                            "SELECT has_sequence_privilege('erp_user',:s,'USAGE')"), {"s": seq}):
                        assert seq == "public." + table + "_id_seq"
                        await conn.execute(text(f"GRANT USAGE ON SEQUENCE {seq} TO erp_user"))
                        undo.append(f"REVOKE USAGE ON SEQUENCE {seq} FROM erp_user")
        try:
            yield _profit_runtime
        finally:
            async with owner.begin() as conn:
                for command in reversed(undo):
                    await conn.execute(text(command))
    finally:
        await owner.dispose()


@pytest_asyncio.fixture
async def management_db(_management_runtime):
    engine = create_async_engine(_management_runtime, poolclass=NullPool)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            assert await session.scalar(text("SELECT current_user")) == "erp_user"
            yield session
            await session.rollback()
    finally:
        await engine.dispose()
