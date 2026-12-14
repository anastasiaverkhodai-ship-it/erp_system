"""Grants confined to a disposable migrated cluster. No DDL on ERP databases."""
import os

import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from fx_fixtures import _profit_runtime, _management_runtime, _treasury_runtime, _fx_runtime


_CREATE = [
    "purchase_return_recognition_events",
    "counterparty_open_items",
    "payment_settlement_allocations",
    "trade_value_correction_events",
    "opening_balances",
    "stock_ledger",
    "stock_balances",
    "stock_lots",
    "inventory_cost_entries",
    "moving_average_movements",
    "moving_average_balances",
]
_READ = [
    "tax_invoices",
    "tax_invoice_lines",
    "tax_invoice_registration_events",
    "accounting_periods",
    "accounting_rule_lines",
    "accounting_rules",
    "accounts",
    "companies",
    "counterparties",
    "document_lines",
    "documents",
    "fixed_asset_depreciations",
    "fixed_asset_disposals",
    "fx_events",
    "invoice_fulfillment_allocations",
    "journal_entries",
    "journal_entry_lines",
    "opening_balance_details",
    "payments",
    "permissions",
    "products",
    "purchase_landed_cost_valuation_events",
    "purchase_return_input_vat_credit_correction_events",
    "purchase_return_vat_adjustment_events",
    "purchase_value_correction_fifo_impact_events",
    "purchase_value_correction_input_vat_credit_correction_events",
    "purchase_value_correction_ma_replay_events",
    "purchase_value_correction_vat_adjustment_events",
    "role_permissions",
    "sales_recognition_events",
    "sales_return_cost_restoration_events",
    "sales_return_recognition_events",
    "tax_calculations",
    "tax_credit_evidence",
    "tax_invoice_correction_lines",
    "tax_invoice_correction_registration_events",
    "tax_invoice_corrections",
    "tax_invoice_credit_evidence_links",
    "tax_recognition_events",
    "trade_documents",
    "trade_fulfillment_lines",
    "trade_return_events",
    "user_companies",
    "user_company_roles",
    "users",
    "vat_advance_bridge_events",
    "warehouse_transfer_lines",
    "warehouse_transfer_valuation_layers",
    "warehouses"
]


@pytest_asyncio.fixture(scope="module")
async def _reports_runtime(_fx_runtime):
    from tests.hr.payroll_migrated_evidence_fixtures import require_private_socket
    observer = make_url(os.environ["ERP_TEST_OBSERVER_DATABASE_URL"])
    directory = require_private_socket(_fx_runtime, observer)
    owner = create_async_engine(observer, poolclass=NullPool)
    undo = []
    try:
        async with owner.begin() as conn:
            assert await conn.scalar(text("select current_database()")) == _fx_runtime.database
            assert await conn.scalar(text("show data_directory")) == str(directory / "pg")
            assert not await conn.scalar(text("show listen_addresses"))
            assert await conn.scalar(text("select version_num from alembic_version")) == "p20ctl261214"
            if not await conn.scalar(text(
                    "SELECT has_column_privilege('erp_user','opening_balances','id','UPDATE')")):
                await conn.execute(text("GRANT UPDATE (id) ON public.opening_balances TO erp_user"))
                undo.append("REVOKE UPDATE (id) ON public.opening_balances FROM erp_user")
            for table in sorted(_CREATE + _READ):
                operations = ["SELECT"]
                if table in _CREATE:
                    operations.append("INSERT")
                for op in operations:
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
            yield _fx_runtime
        finally:
            async with owner.begin() as conn:
                for command in reversed(undo):
                    await conn.execute(text(command))
    finally:
        await owner.dispose()


@pytest_asyncio.fixture
async def reports_db(_reports_runtime):
    engine = create_async_engine(_reports_runtime, poolclass=NullPool)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            assert await session.scalar(text("SELECT current_user")) == "erp_user"
            yield session
            await session.rollback()
    finally:
        await engine.dispose()
