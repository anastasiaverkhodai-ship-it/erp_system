"""Only the disposable migrated cluster, with individual grants undone at teardown."""
import os

import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from tests.hr.payroll_migrated_evidence_fixtures import require_private_socket

INSERT = """company_vat_policies counterparty_vat_registrations reservation_movements
stock_lot_consumptions customer_advance_clearing_events supplier_advance_clearing_events""".split()
UPDATE = {
    "counterparty_open_items": ("status",),
    "invoice_fulfillment_allocations": ("status", "reversed_by", "reversed_at"),
    "payment_settlement_allocations": ("status", "reversed_by", "reversed_at"),
    "stock_lots": ("remaining_quantity",),
}
# SELECT FOR UPDATE also requires an UPDATE privilege on at least one column.
LOCK = """trade_fulfillments stock_lot_consumptions customer_advance_clearing_events supplier_advance_clearing_events input_vat_fulfillment_bridge_events
trade_fulfillment_lines tax_calculations tax_recognition_events tax_credit_evidence
purchase_value_correction_allocation_events purchase_value_correction_vat_adjustment_events
purchase_return_recognition_events purchase_return_vat_adjustment_events sales_recognition_events""".split()
READ = """purchase_value_correction_allocation_events input_vat_credit_claims
input_vat_fulfillment_bridge_events order_vat_advance_lines order_vat_advance_transfers""".split()


@pytest_asyncio.fixture(scope="module")
async def lifecycle_runtime(_desk_runtime):
    observer = make_url(os.environ["ERP_TEST_OBSERVER_DATABASE_URL"])
    directory = require_private_socket(_desk_runtime, observer)
    engine = create_async_engine(observer, poolclass=NullPool)
    undo = []
    try:
        async with engine.begin() as conn:
            assert await conn.scalar(text("select current_database()")) == _desk_runtime.database
            assert await conn.scalar(text("show data_directory")) == str(directory / "pg")
            assert not await conn.scalar(text("show listen_addresses"))
            assert await conn.scalar(text("select version_num from alembic_version")) == "p21ex261214"
            for table, columns in {**UPDATE, **dict.fromkeys(LOCK, ("id",))}.items():
                assert table.isascii() and table.isidentifier()
                for column in columns:
                    assert column.isascii() and column.isidentifier()
                    if not await conn.scalar(
                        text("select has_column_privilege('erp_user', :t, :c, 'UPDATE')"),
                        {"t": table, "c": column},
                    ):
                        await conn.execute(text(f"GRANT UPDATE ({column}) ON public.{table} TO erp_user"))
                        undo.append(f"REVOKE UPDATE ({column}) ON public.{table} FROM erp_user")
            for table in sorted(set(INSERT + READ)):
                assert table.isascii() and table.isidentifier()
                ops = ["SELECT", "INSERT"] if table in INSERT else ["SELECT"]
                for op in ops:
                    if not await conn.scalar(text("select has_table_privilege('erp_user',:t,:p)"),
                                             {"t": table, "p": op}):
                        await conn.execute(text(f"GRANT {op} ON public.{table} TO erp_user"))
                        undo.append(f"REVOKE {op} ON public.{table} FROM erp_user")
                if table in INSERT:
                    seq = await conn.scalar(text("select pg_get_serial_sequence(:t,'id')"), {"t": table})
                    if seq and not await conn.scalar(text(
                            "select has_sequence_privilege('erp_user',:s,'USAGE')"), {"s": seq}):
                        assert seq == "public." + table + "_id_seq"
                        await conn.execute(text(f"GRANT USAGE ON SEQUENCE {seq} TO erp_user"))
                        undo.append(f"REVOKE USAGE ON SEQUENCE {seq} FROM erp_user")
        try:
            yield
        finally:
            async with engine.begin() as conn:
                for command in reversed(undo):
                    await conn.execute(text(command))
    finally:
        await engine.dispose()
