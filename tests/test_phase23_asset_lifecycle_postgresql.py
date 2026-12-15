"""Block 23.3 / 23.5. Fixed-asset reversals through the migrated posting guards."""
import os
from datetime import date
from decimal import Decimal as D

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app.models.account import Account
from app.models.fixed_asset import FixedAssetStatus
from app.models.fixed_asset_commissioning import FixedAssetCommissioning
from app.models.journal_entry import JournalEntry
from app.models.journal_entry_line import JournalEntryLine
from app.schemas.fixed_asset_revaluation_impairment import FixedAssetRevaluationImpairmentCreate
from app.services.fixed_asset_commissioning_service import FixedAssetCommissioningError, reverse_commissioning
from app.services.fixed_asset_report_service import get_fixed_asset_gl_reconciliation
from app.services.fixed_asset_revaluation_impairment_service import (
    FixedAssetRevaluationImpairmentError, create_fixed_asset_revaluation_impairment,
    reverse_fixed_asset_revaluation_impairment,
)
from profit_tax_fixtures import _profit_runtime, profit_db
from test_profit_tax_depreciation_postgresql import _charge, _commission, _fixture
from test_profit_tax_ledger_postgresql import _account, _open_month
from tests.hr.payroll_migrated_evidence_fixtures import require_private_socket

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture(scope="module")
async def valuation_runtime(_profit_runtime):
    """Add only the missing valuation grants to the disposable test cluster."""
    observer = make_url(os.environ["ERP_TEST_OBSERVER_DATABASE_URL"])
    directory = require_private_socket(_profit_runtime, observer)
    engine = create_async_engine(observer, poolclass=NullPool)
    table = "public.fixed_asset_revaluation_impairments"
    undo = []
    try:
        async with engine.begin() as conn:
            assert await conn.scalar(text("select current_database()")) == _profit_runtime.database
            assert await conn.scalar(text("show data_directory")) == str(directory / "pg")
            assert not await conn.scalar(text("show listen_addresses"))
            assert await conn.scalar(text("select version_num from alembic_version")) == "p21ex261214"
            if not await conn.scalar(text("select has_table_privilege('erp_user', :t, 'INSERT')"), {"t": table}):
                await conn.execute(text(f"GRANT INSERT ON {table} TO erp_user"))
                undo.append(f"REVOKE INSERT ON {table} FROM erp_user")
            if not await conn.scalar(text(
                "select has_column_privilege('erp_user', :t, 'journal_entry_id', 'UPDATE')"), {"t": table}
            ):
                await conn.execute(text(f"GRANT UPDATE (journal_entry_id) ON {table} TO erp_user"))
                undo.append(f"REVOKE UPDATE (journal_entry_id) ON {table} FROM erp_user")
            seq = await conn.scalar(text("select pg_get_serial_sequence(:t,'id')"), {"t": table})
            if seq and not await conn.scalar(text(
                "select has_sequence_privilege('erp_user', :s, 'USAGE')"), {"s": seq}
            ):
                assert seq == table + "_id_seq"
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


async def _reconcile(db, company_id, source, original, reversal, debit, credit, amount):
    rows = (await db.execute(
        select(JournalEntry.id, JournalEntry.status, JournalEntry.reversal_of_id, source,
               Account.code, JournalEntryLine.debit, JournalEntryLine.credit)
        .select_from(JournalEntry)
        .join(JournalEntryLine, JournalEntryLine.journal_entry_id == JournalEntry.id)
        .join(Account, Account.id == JournalEntryLine.account_id)
        .where(JournalEntry.company_id == company_id, source.is_not(None))
        .order_by(JournalEntry.id, JournalEntryLine.line_no)
    )).all()
    first, second, mirrored_first, mirrored_second = rows
    assert first[:4] == second[:4] == (first.id, "reversed", None, original.id)
    assert mirrored_first[:4] == mirrored_second[:4] == (mirrored_first.id, "posted", first.id, reversal.id)
    assert first[4:] == (debit, amount, 0)
    assert second[4:] == (credit, 0, amount)
    assert mirrored_first[4:] == (debit, 0, amount)
    assert mirrored_second[4:] == (credit, amount, 0)
    report = await get_fixed_asset_gl_reconciliation(
        db, company_id=company_id, date_from=date(2026, 1, 1), date_to=date(2026, 3, 31))
    assert report.matched, report
    return first.id, mirrored_first.id


async def _opening(db, asset):
    return (await db.scalars(select(FixedAssetCommissioning).where(
        FixedAssetCommissioning.company_id == asset.company_id,
        FixedAssetCommissioning.fixed_asset_id == asset.id,
        FixedAssetCommissioning.reversal_of_id.is_(None)))).one()


async def test_reverse_commissioning_keeps_original_costs_and_replays_once(profit_db):
    db = profit_db
    asset, actor, _ = await _fixture(db)
    await _commission(db, asset, actor)
    original = await _opening(db, asset)
    await _open_month(db, asset.company_id, date(2026, 2, 1))
    await db.commit()
    args = dict(company_id=asset.company_id, fixed_asset_id=asset.id, commissioning_id=original.id,
                reversal_date=date(2026, 2, 1), reversed_by=actor.id)
    reversal = await reverse_commissioning(db, **args)
    await db.commit()
    await db.refresh(asset)
    assert asset.status == FixedAssetStatus.READY_FOR_COMMISSIONING and asset.in_service_date is None
    assert asset.original_cost == D("120000.00")
    assert reversal.reversal_of_id == original.id and reversal.cost_snapshot == original.cost_snapshot
    assert (await reverse_commissioning(db, **args)).id == reversal.id
    with pytest.raises(FixedAssetCommissioningError, match="another date"):
        await reverse_commissioning(db, **dict(args, reversal_date=date(2026, 2, 2)))
    await _reconcile(db, asset.company_id, JournalEntry.fixed_asset_commissioning_id,
                     original, reversal, "104", "152", D("120000.00"))


@pytest.mark.parametrize("kind,account,target,debit,credit,change", [
    ("revaluation", "411", "126666.67", "104", "411", "10000.00"),
    ("impairment", "972", "110000.00", "972", "104", "6666.67"),
])
async def test_reverse_valuation_preserves_depreciation_and_links_journal(
    profit_db, valuation_runtime, kind, account, target, debit, credit, change,
):
    db = profit_db
    asset, actor, _ = await _fixture(db)
    await _commission(db, asset, actor)
    await _charge(db, asset, actor, date(2026, 2, 28))
    await _open_month(db, asset.company_id, date(2026, 3, 1))
    data = FixedAssetRevaluationImpairmentCreate(
        operation_type=kind, operation_date=date(2026, 3, 1), carrying_amount_after=D(target),
        counterpart_account_id=(await _account(db, asset.company_id, account)).id, request_key="value")
    original = await create_fixed_asset_revaluation_impairment(db, asset.company_id, asset.id, data, actor.id)
    await db.commit()
    assert original.amount == D(change) and original.carrying_amount_before == D("116666.67")
    assert asset.original_cost == D(target) + D("3333.33")
    with pytest.raises(HTTPException) as blocked:
        await reverse_commissioning(db, company_id=asset.company_id, fixed_asset_id=asset.id,
            commissioning_id=(await _opening(db, asset)).id, reversal_date=date(2026, 3, 2), reversed_by=actor.id)
    assert blocked.value.status_code == 409 and "later" in blocked.value.detail
    args = dict(company_id=asset.company_id, fixed_asset_id=asset.id, operation_id=original.id,
                reversal_date=date(2026, 3, 2), request_key="undo-value", reversed_by=actor.id)
    reversal = await reverse_fixed_asset_revaluation_impairment(db, **args)
    await db.commit()
    await db.refresh(asset)
    assert asset.status == FixedAssetStatus.IN_SERVICE and asset.original_cost == D("120000.00")
    assert reversal.reversal_of_id == original.id and reversal.accumulated_depreciation == D("3333.33")
    assert reversal.carrying_amount_after == D("116666.67")
    assert (await reverse_fixed_asset_revaluation_impairment(db, **args)).id == reversal.id
    with pytest.raises(FixedAssetRevaluationImpairmentError, match="already reversed"):
        await reverse_fixed_asset_revaluation_impairment(db, **dict(args, request_key="second-undo"))
    journal_ids = await _reconcile(db, asset.company_id, JournalEntry.fixed_asset_revaluation_impairment_id,
                                   original, reversal, debit, credit, D(change))
    assert journal_ids == (original.journal_entry_id, reversal.journal_entry_id)
