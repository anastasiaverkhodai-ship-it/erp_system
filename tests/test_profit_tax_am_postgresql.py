"""Real commissionings and posted monthly entries in isolated PostgreSQL."""
from datetime import date
from decimal import Decimal
import json

import pytest
from sqlalchemy import select

from profit_tax_fixtures import profit_db, _profit_runtime
from test_profit_tax_depreciation_postgresql import _fixture, _commission, _charge
from test_profit_tax_ledger_postgresql import _account, post_pair, seed_profit_company

from app.models.fixed_asset import FixedAsset, FixedAssetStatus
from app.models.fixed_asset_acquisition import FixedAssetAcquisitionCost, FixedAssetAcquisitionCostType
from app.models.journal_entry import JournalEntry
from app.models.journal_entry_line import JournalEntryLine
from app.services.fixed_asset_commissioning_service import create_and_post_commissioning
from app.services.fixed_asset_depreciation_service import create_and_post_depreciation
from app.services.profit_tax_am import build_am
from app.services.profit_tax_rules import ProfitTaxRuleError

pytestmark = pytest.mark.asyncio
_FEB = date(2026, 2, 28)
_END = date(2026, 3, 31)


def _confirm(asset, group=4):
    return dict(asset_id=asset.id, tax_group=group, business_use=True,
                no_special_rules=True, source=f"Тестовий акт {asset.asset_number}")


async def _am(db, cid, *assets):
    return await build_am(db, company_id=cid, end=_END, assets=list(assets))


async def _additional(db, first, actor, number, code, when):
    cid = first.company_id
    source = await post_pair(db, cid, actor.id, when, "152", "631", "126010.20")
    line = await db.scalar(select(JournalEntryLine.id).where(
        JournalEntryLine.journal_entry_id == source.id, JournalEntryLine.debit > 0))
    asset = FixedAsset(
        company_id=cid, asset_group_id=first.asset_group_id, asset_number=number, name=number,
        acquisition_date=when, status=FixedAssetStatus.READY_FOR_COMMISSIONING,
        original_cost=Decimal("126010.20"), salvage_value=Decimal("6000.00"), useful_life_months=36,
        depreciation_method=first.depreciation_method,
        asset_account_id=(await _account(db, cid, code)).id,
        accumulated_depreciation_account_id=first.accumulated_depreciation_account_id,
        depreciation_expense_account_id=first.depreciation_expense_account_id, created_by=actor.id)
    db.add(asset)
    await db.flush()
    db.add(FixedAssetAcquisitionCost(
        company_id=cid, fixed_asset_id=asset.id, source_journal_entry_line_id=line,
        cost_type=FixedAssetAcquisitionCostType.ACQUISITION, recognition_date=when,
        amount=asset.original_cost, request_key="purchase-" + number, created_by=actor.id))
    await db.flush()
    await create_and_post_commissioning(
        db, company_id=cid, fixed_asset_id=asset.id, request_key="opening-" + number,
        commissioning_date=when, created_by=actor.id)
    for charge_date in (_FEB, _END):
        if charge_date.month > when.month:
            await create_and_post_depreciation(
                db=db, company_id=cid, fixed_asset_id=asset.id, request_key=number + charge_date.isoformat(),
                period_start=charge_date.replace(day=1), period_end=charge_date, posting_date=charge_date,
                created_by=actor.id)
    return asset


async def test_three_groups_and_mid_period_additions_from_actual_postings(profit_db):
    db = profit_db
    asset, actor, _ = await _fixture(db)
    cid = asset.company_id
    await _commission(db, asset, actor)
    await _charge(db, asset, actor, _FEB)
    await _charge(db, asset, actor, _END)
    second = await _additional(db, asset, actor, "T-2", "105", _FEB)
    third = await _additional(db, asset, actor, "T-3", "106", _END)
    first, vehicle, tools = _confirm(asset), _confirm(second, 5), _confirm(third, 6)
    with pytest.raises(ProfitTaxRuleError, match="Бракує"):
        await _am(db, cid, first, vehicle)
    journals = set(await db.scalars(select(JournalEntry.id).where(JournalEntry.company_id == cid)))
    result = await _am(db, cid, tools, vehicle, first)
    assert result == json.loads(json.dumps(result)) == await _am(db, cid, first, vehicle, tools)
    assert result["rows"] == [
        dict(code="A4", tax_group=4, opening="0", closing="116000", tax="4000", asset_ids=[asset.id]),
        dict(code="A5", tax_group=5, opening="0", closing="124010", tax="2000", asset_ids=[second.id]),
        dict(code="A6", tax_group=6, opening="0", closing="126010", tax="0", asset_ids=[third.id]),
    ]
    assert result["a17"] == dict(code="A17", opening="0", closing="366020", tax="6000")
    assert result["book_exact"] == "10000.28" and result["book_total"] == "10000"
    assert result["tax_exact"] == "6000.17" and result["tax_total"] == "6000"
    assert result["assets"][-1]["months"] == []
    origins = {x["purchase_journal_id"] for x in result["assets"]}
    origins.update(x["commissioning_journal_id"] for x in result["assets"])
    origins.update(m["journal_id"] for x in result["assets"] for m in x["months"])
    assert journals == origins == set(await db.scalars(select(JournalEntry.id).where(
        JournalEntry.company_id == cid)))
    assert not db.new and not db.dirty and not db.deleted


async def test_other_company_missing_month_and_wrong_classification_are_blocked(profit_db):
    db = profit_db
    asset, actor, _ = await _fixture(db)
    cid = asset.company_id
    no_assets = await _am(db, cid)  # Purchase only, before commissioning.
    assert no_assets["assets"] == [] and no_assets["rows"] == [] and no_assets["a17"] is None
    assert no_assets["book_total"] == no_assets["tax_total"] == "0"
    await _commission(db, asset, actor)
    other, _ = await seed_profit_company(db)
    assert (await _am(db, other.id))["rows"] == []
    facts = _confirm(asset)
    with pytest.raises(ProfitTaxRuleError, match="зайву"):
        await _am(db, other.id, facts)
    with pytest.raises(ProfitTaxRuleError, match="Бракує"):
        await _am(db, cid)
    with pytest.raises(ProfitTaxRuleError, match="історія"):
        await _am(db, cid, facts)
    for invalid in [dict(tax_group=6), dict(business_use=False), dict(no_special_rules=False),
                    dict(source=" "), dict(tax_group=7)]:
        with pytest.raises(ProfitTaxRuleError, match=f"Картка ОЗ №{asset.id}"):
            await _am(db, cid, {**facts, **invalid})


@pytest.mark.parametrize("when,dr,cr,reason", [
    (_END, "92", "131", "проводки"), (_END, "125", "154", "проводки"),
    (date(2025, 12, 31), "104", "152", "залишки"),
])
async def test_no_empty_worksheet_for_unexplained_ledger_entries(profit_db, when, dr, cr, reason):
    company, actor = await seed_profit_company(profit_db)
    await post_pair(profit_db, company.id, actor.id, when, dr, cr, "150000.00")
    with pytest.raises(ProfitTaxRuleError, match=reason):
        await _am(profit_db, company.id)
