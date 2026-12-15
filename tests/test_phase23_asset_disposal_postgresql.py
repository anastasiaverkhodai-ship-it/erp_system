"""Asset disposal and dated reversal on the migrated, immutable PostgreSQL ledger."""
import os
from datetime import date
from decimal import Decimal as D

import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app.models.account import Account
from app.models.fixed_asset import FixedAssetStatus
from app.models.fixed_asset_disposal import FixedAssetDisposal
from app.models.journal_entry import JournalEntry as Journal, JournalEntryStatus
from app.models.journal_entry_line import JournalEntryLine as Line
from app.schemas.fixed_asset_disposal import FixedAssetDisposalCreate
from app.services.accounting_reversal import AccountingReversalError, reverse_journal_entry
from app.services.fixed_asset_disposal_service import (
    FixedAssetDisposalError, create_fixed_asset_disposal, reverse_fixed_asset_disposal,
)
from profit_tax_fixtures import _profit_runtime, profit_db
from test_profit_tax_depreciation_postgresql import _charge, _commission, _fixture
from test_profit_tax_ledger_postgresql import _account, _open_month
from tests.hr.payroll_migrated_evidence_fixtures import require_private_socket


pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture(scope="module", autouse=True)
async def _disposal_runtime(_profit_runtime):
    observer = make_url(os.environ["ERP_TEST_OBSERVER_DATABASE_URL"])
    directory = require_private_socket(_profit_runtime, observer)
    engine = create_async_engine(observer, poolclass=NullPool)
    undo = []
    try:
        async with engine.begin() as conn:
            assert await conn.scalar(text("select current_database()")) == _profit_runtime.database
            assert await conn.scalar(text("show data_directory")) == str(directory / "pg")
            assert not await conn.scalar(text("show listen_addresses"))
            assert await conn.scalar(text("select version_num from alembic_version")) == "p21ex261214"
            for check, grant in (
                ("has_table_privilege('erp_user','fixed_asset_disposals','INSERT')",
                 "INSERT ON public.fixed_asset_disposals"),
                ("has_column_privilege('erp_user','fixed_asset_disposals','journal_entry_id','UPDATE')",
                 "UPDATE (journal_entry_id) ON public.fixed_asset_disposals"),
                ("has_sequence_privilege('erp_user','fixed_asset_disposals_id_seq','USAGE')",
                 "USAGE ON SEQUENCE public.fixed_asset_disposals_id_seq"),
            ):
                if not await conn.scalar(text("SELECT " + check)):
                    await conn.execute(text(f"GRANT {grant} TO erp_user"))
                    undo.append((check, grant))
        try:
            yield
        finally:
            async with engine.begin() as conn:
                for check, grant in reversed(undo):
                    await conn.execute(text(f"REVOKE {grant} FROM erp_user"))
                    assert not await conn.scalar(text("SELECT " + check))
    finally:
        await engine.dispose()


async def _posted(db, cid, operation):
    head = (await db.execute(select(
        Journal.status, Journal.fixed_asset_disposal_id, Journal.reversal_of_id, Journal.entry_date,
    ).where(Journal.company_id == cid, Journal.id == operation.journal_entry_id,
            Journal.posted_at.is_not(None)))).one()
    assert head.fixed_asset_disposal_id == operation.id
    assert head.entry_date == operation.disposal_date
    lines = (await db.execute(select(Account.code, Line.debit - Line.credit)
                             .join_from(Line, Account, Account.id == Line.account_id)
                             .where(Line.journal_entry_id == operation.journal_entry_id, Account.company_id == cid)
                             .order_by(Line.line_no))).all()
    return head.status, head.reversal_of_id, lines


@pytest.mark.parametrize("fraction,cost,depreciation,carrying", [
    ("1", "120000.00", "3333.33", "116666.67"),
    ("0.5", "60000.00", "1666.67", "58333.33"),
])
async def test_disposal_reversal_preserves_original_links_amounts_and_retries(
    profit_db, fraction, cost, depreciation, carrying,
):
    db = profit_db
    asset, actor, _ = await _fixture(db)
    cid, aid = asset.company_id, asset.id
    await _commission(db, asset, actor)
    await _charge(db, asset, actor, date(2026, 2, 28))
    day, next_day = date(2026, 3, 10), date(2026, 3, 11)
    await _open_month(db, cid, day)
    data = FixedAssetDisposalCreate(disposal_date=day, disposal_account_id=(await _account(db, cid, "976")).id,
                                     disposal_fraction=D(fraction), request_key="dispose")
    original = await create_fixed_asset_disposal(db, cid, aid, data, actor.id)
    await db.commit()
    assert (original.original_cost, original.accumulated_depreciation, original.carrying_amount) == (
        D(cost), D(depreciation), D(carrying))
    expected = [("131", D(depreciation)), ("976", D(carrying)), ("104", -D(cost))]
    assert await _posted(db, cid, original) == (JournalEntryStatus.POSTED, None, expected)
    await db.refresh(asset)
    if fraction == "1":
        assert asset.status == FixedAssetStatus.DISPOSED
    else:
        assert asset.status == FixedAssetStatus.IN_SERVICE and asset.original_cost == D("60000.00")

    assert (await create_fixed_asset_disposal(db, cid, aid, data, actor.id)).id == original.id
    with pytest.raises(FixedAssetDisposalError, match="different payload"):
        await create_fixed_asset_disposal(db, cid, aid, data.model_copy(update={"disposal_date": next_day}), actor.id)
    with pytest.raises(AccountingReversalError, match="disposal lifecycle"):
        await reverse_journal_entry(db, cid, original.journal_entry_id, next_day, actor.id)

    undo = await reverse_fixed_asset_disposal(db, cid, aid, original.id, next_day, "undo", actor.id)
    await db.commit()
    assert undo.reversal_of_id == original.id
    assert await _posted(db, cid, original) == (JournalEntryStatus.REVERSED, None, expected)
    assert await _posted(db, cid, undo) == (JournalEntryStatus.POSTED, original.journal_entry_id,
                                            [(code, -value) for code, value in expected])
    await db.refresh(asset)
    assert asset.status == FixedAssetStatus.IN_SERVICE and asset.original_cost == D("120000.00")
    for key in ("undo", "repeat-undo"):
        assert (await reverse_fixed_asset_disposal(db, cid, aid, original.id, next_day, key, actor.id)).id == undo.id
    with pytest.raises(FixedAssetDisposalError, match="different payload"):
        await reverse_fixed_asset_disposal(db, cid, aid, original.id, day, "undo", actor.id)
    assert list(await db.scalars(select(FixedAssetDisposal.id).where(
        FixedAssetDisposal.company_id == cid).order_by(FixedAssetDisposal.id))) == [original.id, undo.id]
    assert list(await db.scalars(select(Journal.id).where(
        Journal.company_id == cid, Journal.entry_date >= day).order_by(Journal.id))) == [
            original.journal_entry_id, undo.journal_entry_id]
