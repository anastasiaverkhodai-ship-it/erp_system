"""Synthetic companies and posted GL lines on a migrated private database only."""
from datetime import date
from decimal import Decimal
import json

import pytest
from sqlalchemy import func, select

from management_fixtures import _profit_runtime, _management_runtime, management_db
from test_profit_tax_ledger_postgresql import _open_month, post_pair, seed_profit_company
from test_management_sales_postgresql import _sale
from tests.hr.test_employee_foundation import employee_engine
from app.models.company import Company
from app.models.journal_entry import JournalEntry
from app.services.accounting_reversal import reverse_journal_entry
from app.services.budget_actuals import _METRICS, read_actuals
from app.services.management_ledger import ManagementLedgerError


pytestmark = pytest.mark.asyncio
JAN = date(2026, 1, 31)
FEB = date(2026, 2, 1)


async def test_actuals_reconcile_seven_independent_views_and_protect_tenants(management_db):
    db = management_db
    company, actor = await seed_profit_company(db)
    other, owner = await seed_profit_company(db)
    await post_pair(db, other.id, owner.id, JAN, "361", "702", "9901.03")
    await post_pair(db, other.id, owner.id, JAN, "92", "661", "1000.00", draft=True)
    await post_pair(db, company.id, actor.id, FEB, "311", "361", "1234.56")
    for debit, credit, amount in [
        ("361", "702", "120.00"), ("702", "641", "20.00"), ("704", "361", "6"), ("641", "704", "1"),
        ("281", "631", "40.01"), ("644", "631", "8"), ("631", "281", "10.00"),
        ("282", "281", "12"), ("902", "281", "10"), ("281", "902", "1"),
        ("92", "661", "25.05"), ("661", "641", "4.50"), ("92", "651", "5.51"), ("93", "631", "2"),
        ("152", "631", "70"), ("104", "152", "70"),
        ("311", "361", "97"), ("301", "311", "20"), ("661", "301", "15"),
        ("631", "311", "35"), ("641", "311", "4.50"),
    ]:
        await post_pair(db, company.id, actor.id, JAN, debit, credit, amount)
    count = select(func.count()).select_from(JournalEntry)
    before = await db.scalar(count)
    data = await read_actuals(db, company.id, 2026, 1)
    assert data == await read_actuals(db, company.id, 2026, 1)
    assert not db.new and not db.dirty and await db.scalar(count) == before
    assert data["warnings"] == []
    assert data["months"] == [dict(month=1, available=True, warnings=[], sales="95.00", purchases="30.01",
        payroll="25.05", opex="32.56", capex="70.00", cash_in="97.00", cash_out="54.50")]
    assert json.loads(json.dumps(data)) == data
    for metric in _METRICS:
        sources = [r for r in data["sources"] if r["metric"] == metric]
        assert all(r["journal_line_ids"] and r["account_codes"] and r["entry_date"] == JAN.isoformat()
                   and not {"description", "actor_id", "employee_id", "payroll_calculation_id"} & r.keys()
                   for r in sources)
        assert sum(Decimal(r["amount"]) for r in sources) == Decimal(data["months"][0][metric])


async def test_posted_cash_payroll_and_investment_reversals_change_their_original_metric(management_db):
    db = management_db
    company, actor = await seed_profit_company(db)
    previous = date(2025, 12, 31)
    pair = db, company.id, actor.id, previous
    originals = [await post_pair(*pair, dr, cr, amount) for dr, cr, amount in (
        ("311", "361", "900"), ("631", "311", "5.03"), ("92", "661", "41"),
        ("152", "631", "9"), ("104", "152", "9"), ("201", "631", "2.50"),
    )]
    await _open_month(db, company.id, JAN)
    for entry in originals:
        await reverse_journal_entry(db, company.id, entry.id, JAN, actor.id)
    data = await read_actuals(db, company.id, 2026, 1)
    assert data["months"] == [dict(month=1, available=True, warnings=[], sales="0.00", purchases="-2.50",
        payroll="-41.00", opex="-41.00", capex="-9.00", cash_in="-900.00", cash_out="-5.03")]
    assert {s["reversal_of_id"] for s in data["sources"]} == {e.id for i, e in enumerate(originals) if i != 4}
    prior = (await read_actuals(db, company.id, 2025, 12))["months"][-1]
    assert prior["available"] and prior["cash_in"] == "900.00" and prior["cash_out"] == "5.03"


async def test_missing_and_draft_months_are_distinct_from_verified_zero_and_net_sales(management_db):
    db = management_db
    company, actor = await seed_profit_company(db)
    await _open_month(db, company.id, FEB)
    await _sale(db, company, actor, vat=True)
    await post_pair(db, company.id, actor.id, date(2026, 4, 1), "361", "702", "25", draft=True)
    await post_pair(db, company.id, actor.id, date(2026, 4, 1), "92", "631", "10")
    data = await read_actuals(db, company.id, 2026, 4)
    jan, feb, mar, apr = data["months"]
    assert not jan["available"] and jan["warnings"]
    assert feb["available"] and all(feb[k] == "0.00" for k in _METRICS)
    assert mar["available"] and mar["sales"] == "100.00" and mar["purchases"] == "0.00"
    assert not apr["available"] and apr["warnings"] and apr["sales"] == "0.00" and apr["opex"] == "10.00"
    assert len(data["warnings"]) == 2


async def test_inactive_wrong_chart_and_manual_close_are_not_silent_zeros(management_db):
    db = management_db
    foreign = Company(name="Тест 186", chart_of_accounts_template="simplified_186")
    inactive = Company(name="Неактивне", is_active=False)
    db.add_all((foreign, inactive))
    await db.flush()
    for c in (foreign, inactive):
        with pytest.raises(ManagementLedgerError):
            await read_actuals(db, c.id, 2026, 1)
    company, actor = await seed_profit_company(db)
    await post_pair(db, company.id, actor.id, JAN, "702", "791", "99")
    data = await read_actuals(db, company.id, 2026, 1)
    assert not data["months"][0]["available"] and data["warnings"] and not data["sources"]


async def test_real_payroll_attendance_tax_posting_and_cross_month_reversal(_management_runtime, employee_engine):
    # Reuse the isolated employee schema and its attendance fixture in the private cluster.
    from sqlalchemy.ext.asyncio import AsyncSession
    from test_payroll_minimum_wage_postgresql import inputs
    from test_profit_tax_ledger_postgresql import _account
    from app.models.payroll_statutory import PayrollStatutoryComponent as Component
    from app.services.payroll_calculation_service import calculate_payroll_input
    from app.services.payroll_statutory_service import create_statutory_rate, calculate_payroll_statutory_result
    from app.services.payroll_accounting_service import (
        generate_and_post_payroll_journal_entry, reverse_payroll_journal_entry,
    )

    async with AsyncSession(employee_engine, expire_on_commit=False) as db:
        fixture, source = await inputs(db)
        cid, actor = fixture["company"], fixture["actor"]
        calc = await calculate_payroll_input(db, company_id=cid, payroll_input_id=source.id, calculated_by=actor)
        for component, rate in ((Component.PERSONAL_INCOME_TAX, ".18"), (Component.MILITARY_LEVY, ".05"),
                                (Component.UNIFIED_SOCIAL_CONTRIBUTION, ".22")):
            await create_statutory_rate(db, company_id=cid, component=component, rate=Decimal(rate),
                                        effective_from=date(2026, 1, 1), effective_to=None, actor_user_id=actor)
        tax = await calculate_payroll_statutory_result(db, company_id=cid, payroll_calculation_id=calc.id,
                                                       actor_user_id=actor)
        for code in ("92", "66", "64", "65"):
            account = await _account(db, cid, code)
            account.is_system = True
        await db.flush()
        sep, oct_day = date(2026, 9, 30), date(2026, 10, 1)
        for day in (sep, oct_day):
            await _open_month(db, cid, day)
        original = await generate_and_post_payroll_journal_entry(
            db, company_id=cid, payroll_calculation_id=calc.id, created_by=actor)
        original_month = (await read_actuals(db, cid, 2026, 9))["months"][-1]
        assert original_month["available"]
        gross = Decimal(original_month["payroll"])
        assert gross == calc.gross_amount == tax.net_amount + tax.employee_withholding_amount == Decimal("9283.36")
        assert Decimal(original_month["opex"]) == gross + tax.employer_contribution_amount == Decimal("11325.70")
        reversal = await reverse_payroll_journal_entry(db, company_id=cid, payroll_calculation_id=calc.id,
                                                       reversal_date=oct_day, reversed_by=actor)
        result = await read_actuals(db, cid, 2026, 10)
        before, after = result["months"][-2:]
        assert before == original_month and after["available"]
        assert after["payroll"] == "-9283.36" and after["opex"] == "-11325.70"
        assert before["cash_out"] == after["cash_out"] == "0.00"
        assert [s["journal_entry_id"] for s in result["sources"] if s["metric"] == "payroll"] == [
            original.id, reversal.id]
