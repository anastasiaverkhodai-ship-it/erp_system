"""Short-lived application-role grants on the private migrated PostgreSQL cluster."""
import os

import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app.services.vat_register_service import TABLES
from tests.hr.payroll_migrated_evidence_fixtures import require_private_socket

_INSERT = set("""counterparties products warehouses trade_documents trade_document_lines
    counterparty_open_items payments counterparty_vat_registrations payment_settlement_allocations
    tax_calculations tax_recognition_events vat_declaration_source_lines vat_declaration_status_events
    idempotency_records idempotency_results""".split())
_READ = set(TABLES) | set("""invoice_fulfillment_allocations trade_fulfillments documents
    vat_declaration_carry_forward_lines vat_advance_bridge_events order_vat_advances""".split())
_LOCK = set("counterparties tax_calculations tax_recognition_events vat_declarations vat_declaration_status_events vat_advance_bridge_events".split())


@pytest_asyncio.fixture(scope="module", autouse=True)
async def recognition_runtime(export_runtime, _profit_runtime):
    observer = make_url(os.environ["ERP_TEST_OBSERVER_DATABASE_URL"])
    directory = require_private_socket(_profit_runtime, observer)
    owner = create_async_engine(observer, poolclass=NullPool)
    undo = []
    try:
        async with owner.begin() as conn:
            assert await conn.scalar(text("select current_database()")) == _profit_runtime.database
            assert await conn.scalar(text("show data_directory")) == str(directory / "pg")
            assert not await conn.scalar(text("show listen_addresses"))
            assert await conn.scalar(text("select version_num from alembic_version")) == "p21ex261214"
            for table in sorted(_INSERT | _READ | _LOCK):
                assert table.isascii() and table.isidentifier()
                for op in ("SELECT", "INSERT"):
                    if op == "INSERT" and table not in _INSERT:
                        continue
                    if not await conn.scalar(text("SELECT has_table_privilege('erp_user',:t,:p)"),
                                             {"t": table, "p": op}):
                        await conn.execute(text(f"GRANT {op} ON public.{table} TO erp_user"))
                        undo.append(f"REVOKE {op} ON public.{table} FROM erp_user")
                columns = ("id",) if table in _LOCK else ()
                if table == "payment_settlement_allocations":
                    columns = ("status", "reversed_by", "reversed_at")
                if table == "idempotency_records":
                    columns = ("status", "updated_at", "finished_at")
                if table == "accounts":
                    columns = ("parent_id",)
                for col in columns:
                    if not await conn.scalar(text("SELECT has_column_privilege('erp_user',:t,:col,'UPDATE')"),
                                             {"t": table, "col": col}):
                        await conn.execute(text(f"GRANT UPDATE ({col}) ON public.{table} TO erp_user"))
                        undo.append(f"REVOKE UPDATE ({col}) ON public.{table} FROM erp_user")
                if table in _INSERT:
                    seq = await conn.scalar(text("SELECT pg_get_serial_sequence(:t,'id')"), {"t": table})
                    if seq and not await conn.scalar(text(
                            "SELECT has_sequence_privilege('erp_user',:s,'USAGE')"), {"s": seq}):
                        assert seq == "public." + table + "_id_seq"
                        await conn.execute(text(f"GRANT USAGE ON SEQUENCE {seq} TO erp_user"))
                        undo.append(f"REVOKE USAGE ON SEQUENCE {seq} FROM erp_user")
        try:
            yield
        finally:
            async with owner.begin() as conn:
                for command in reversed(undo):
                    await conn.execute(text(command))
    finally:
        await owner.dispose()
