"""Only on a freshly migrated private-socket test cluster. No live DB fallback."""
import os

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool


# Existing document tables needed to seed a synthetic company's ledger.
# The two new tax tables get only the privileges from the actual migration.
_CREATE = """
    companies users user_company_roles user_companies role_permissions roles permissions
    accounts accounting_periods journal_entries journal_entry_lines year_end_closings
    fixed_asset_acquisition_costs fixed_assets fixed_asset_groups fixed_asset_commissionings fixed_asset_depreciations
""".split()
_READ = """
    payroll_severance_adjustment_journals payroll_severance_independent_reviews payroll_sick_correction_applications
    purchase_landed_cost_capitalizations purchase_landed_cost_events
    cash_desks payments payroll_disbursements payroll_insurance_funding payroll_insurance_funding_lines
    payroll_sick_payroll_revisions purchase_landed_cost_valuation_events opening_balances
    fixed_asset_repair_improvements fixed_asset_disposals fixed_asset_revaluation_impairments
    fixed_asset_opening_balances fixed_asset_card_history sales_recognition_events
    sales_return_recognition_events tax_recognition_events vat_advance_bridge_events
    tax_invoice_correction_lines
""".split()
_LOCK = "accounts companies fixed_asset_acquisition_costs fixed_asset_depreciations journal_entry_lines".split()
_CHANGE = "fixed_asset_commissionings fixed_assets accounting_periods journal_entries year_end_closings".split()


@pytest_asyncio.fixture(scope="module")
async def _profit_runtime():
    if os.getenv("RUN_POSTGRES_E2E") != "1":
        pytest.skip("Disposable PostgreSQL required")
    from tests.hr.payroll_migrated_evidence_fixtures import require_private_socket
    runtime = make_url(os.environ["DATABASE_URL"])
    observer = make_url(os.environ["ERP_TEST_OBSERVER_DATABASE_URL"])
    directory = require_private_socket(runtime, observer)
    owner = create_async_engine(observer, poolclass=NullPool)
    undo = []
    try:
        async with owner.begin() as conn:
            assert await conn.scalar(text("select current_database()")) == runtime.database
            assert await conn.scalar(text("show data_directory")) == str(directory / "pg")
            assert not await conn.scalar(text("show listen_addresses"))
            assert await conn.scalar(text("select version_num from alembic_version")) == "p21ex261214"
            for table in sorted(set(_CREATE + _READ)):
                operations = ["SELECT"]
                if table in _CREATE:
                    operations.append("INSERT")
                if table in _CHANGE:
                    operations.append("UPDATE")
                for op in operations:
                    if not await conn.scalar(text("SELECT has_table_privilege('erp_user', :t, :p)"),
                                             {"t": table, "p": op}):
                        await conn.execute(text(f"GRANT {op} ON public.{table} TO erp_user"))
                        undo.append(f"REVOKE {op} ON public.{table} FROM erp_user")
                if table in _LOCK and not await conn.scalar(text(
                        "SELECT has_column_privilege('erp_user', :t,'id','UPDATE')"), {"t": table}):
                    await conn.execute(text(f"GRANT UPDATE (id) ON public.{table} TO erp_user"))
                    undo.append(f"REVOKE UPDATE (id) ON public.{table} FROM erp_user")
                if table in _CREATE and table not in ("role_permissions", "user_company_roles", "user_companies"):
                    seq = await conn.scalar(text("SELECT pg_get_serial_sequence(:t,'id')"), {"t": table})
                    if seq and not await conn.scalar(text(
                            "SELECT has_sequence_privilege('erp_user',:s,'USAGE')"), {"s": seq}):
                        assert seq == "public." + table + "_id_seq"
                        await conn.execute(text(f"GRANT USAGE ON SEQUENCE {seq} TO erp_user"))
                        undo.append(f"REVOKE USAGE ON SEQUENCE {seq} FROM erp_user")
        try:
            yield runtime
        finally:
            async with owner.begin() as conn:
                for command in reversed(undo):
                    await conn.execute(text(command))
    finally:
        await owner.dispose()


@pytest_asyncio.fixture
async def profit_db(_profit_runtime):
    engine = create_async_engine(_profit_runtime, poolclass=NullPool)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            assert await session.scalar(text("SELECT current_user")) == "erp_user"
            yield session
            await session.rollback()
    finally:
        await engine.dispose()
