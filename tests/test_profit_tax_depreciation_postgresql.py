"""Synthetic source document, real commissioning, monthly postings and preview."""
from datetime import date
from decimal import Decimal
import json

import pytest
from sqlalchemy import func, select

from profit_tax_fixtures import profit_db, _profit_runtime
from test_profit_tax_ledger_postgresql import seed_profit_company, _account, _open_month, post_pair

from app.models.fixed_asset import (
    FixedAsset, FixedAssetDepreciationMethod, FixedAssetGroup, FixedAssetStatus,
)
from app.models.fixed_asset_acquisition import FixedAssetAcquisitionCost, FixedAssetAcquisitionCostType
from app.models.journal_entry import JournalEntry
from app.models.journal_entry_line import JournalEntryLine
from app.services.fixed_asset_commissioning_service import create_and_post_commissioning
from app.services.fixed_asset_depreciation_service import create_and_post_depreciation
from app.services.profit_tax_depreciation import read_tax_depreciation

pytestmark = pytest.mark.asyncio
_Q1 = date(2026, 3, 31)


async def _fixture(db, code="104", *, tenant=None):
    company, actor = tenant or await seed_profit_company(db)
    cid = company.id
    group = FixedAssetGroup(company_id=cid, code="EQ", name="Тестова група")
    db.add(group)
    await db.flush()
    acquired = date(2026, 1, 10)
    source = await post_pair(db, cid, actor.id, acquired, "152", "631", "120000.00")
    line = await db.scalar(select(JournalEntryLine).where(
        JournalEntryLine.journal_entry_id == source.id, JournalEntryLine.debit > 0))
    asset = FixedAsset(
        company_id=cid, asset_group_id=group.id, asset_number="T-1", name="Тестовий об’єкт",
        acquisition_date=acquired, status=FixedAssetStatus.READY_FOR_COMMISSIONING,
        original_cost=Decimal("120000.00"), salvage_value=Decimal("0.00"), useful_life_months=36,
        depreciation_method=FixedAssetDepreciationMethod.STRAIGHT_LINE,
        asset_account_id=(await _account(db, cid, code)).id,
        accumulated_depreciation_account_id=(await _account(db, cid, "131")).id,
        depreciation_expense_account_id=(await _account(db, cid, "92")).id,
        created_by=actor.id)
    db.add(asset)
    await db.flush()
    db.add(FixedAssetAcquisitionCost(
        company_id=cid, fixed_asset_id=asset.id, source_journal_entry_line_id=line.id,
        cost_type=FixedAssetAcquisitionCostType.ACQUISITION, recognition_date=acquired,
        amount=Decimal("120000.00"), request_key="purchase", created_by=actor.id))
    await db.flush()
    return asset, actor, source.id


async def _commission(db, asset, actor):
    await create_and_post_commissioning(
        db, company_id=asset.company_id, fixed_asset_id=asset.id, request_key="opening",
        commissioning_date=date(2026, 1, 31), created_by=actor.id)


async def _charge(db, asset, actor, when):
    await _open_month(db, asset.company_id, when)
    return await create_and_post_depreciation(
        db=db, company_id=asset.company_id, fixed_asset_id=asset.id, request_key=when.isoformat(),
        period_start=when.replace(day=1), period_end=when, posting_date=when, created_by=actor.id)


async def _preview(db, asset, **kwargs):
    args = dict(company_id=asset.company_id, asset_id=asset.id, end=_Q1, tax_group=4,
                business_use=True, no_special_rules=True, source="Тестовий акт Т-1")
    return await read_tax_depreciation(db, **{**args, **kwargs})


@pytest.mark.parametrize("code,group,tax,difference", [
    ("104", 4, "4000.00", "2666.66"), ("105", 5, "4000.00", "2666.66"),
    ("106", 6, "5000.00", "1666.66"),
])
async def test_real_postings_and_repeat_preview_are_reconciled(profit_db, code, group, tax, difference):
    db = profit_db
    asset, actor, purchase_id = await _fixture(db, code)
    await _commission(db, asset, actor)
    feb = await _charge(db, asset, actor, date(2026, 2, 28))
    mar = await _charge(db, asset, actor, _Q1)
    ids = set((await db.scalars(select(JournalEntry.id).where(
        JournalEntry.company_id == asset.company_id))).all())
    result = await _preview(db, asset, tax_group=group)
    assert result == json.loads(json.dumps(result)) == await _preview(db, asset, tax_group=group)
    assert result["book_depreciation"] == "6666.66"
    assert result["tax_depreciation"] == tax and result["difference"] == difference
    assert [m["depreciation_id"] for m in result["months"]] == [feb.id, mar.id]
    assert purchase_id == result["purchase_journal_id"]
    assert ids == {purchase_id, result["commissioning_journal_id"],
                   *(m["journal_id"] for m in result["months"])}
    assert await db.scalar(select(func.count()).select_from(JournalEntry).where(
        JournalEntry.company_id == asset.company_id)) == len(ids) == 4
    assert not db.new and not db.dirty and not db.deleted


async def test_missing_month_wrong_group_and_company_are_rejected(profit_db):
    db = profit_db
    asset, actor, _ = await _fixture(db)
    other, _ = await seed_profit_company(db)
    with pytest.raises(ValueError, match="введене"):
        await _preview(db, asset)
    await _commission(db, asset, actor)
    with pytest.raises(ValueError, match="введене"):
        await _preview(db, asset, company_id=other.id)
    with pytest.raises(ValueError, match="Рахунки"):
        await _preview(db, asset, tax_group=5)
    await _charge(db, asset, actor, date(2026, 2, 28))
    with pytest.raises(ValueError, match="історія"):
        await _preview(db, asset)
