"""Synthetic documents in an isolated migrated PostgreSQL company."""
from calendar import monthrange
from datetime import date
from decimal import Decimal
import json
from uuid import uuid4

import pytest
from sqlalchemy import select

from profit_tax_fixtures import profit_db, _profit_runtime
from app.models.account import Account
from app.models.accounting_period import AccountingPeriod
from app.models.company import Company
from app.models.journal_entry import JournalEntry, JournalEntryStatus
from app.models.journal_entry_line import JournalEntryLine
from app.models.user import User
from app.services.accounting_posting import post_journal_entry
from app.services.accounting_reversal import reverse_journal_entry
from app.services.chart_of_accounts_template_types import ChartOfAccountsTemplateType
from app.services.profit_tax_ledger import read_profit_ledger
from app.services.ukrainian_chart_synthetic_metadata import get_ukrainian_synthetic_account_metadata

pytestmark = pytest.mark.asyncio


async def seed_profit_company(db):
    company = Company(name="Тестове підприємство " + uuid4().hex)
    user = User(email=uuid4().hex + "@example.invalid", password_hash="SYNTHETIC",
                first_name="Тест", last_name="Бухгалтер", is_active=True)
    db.add_all((company, user))
    await db.flush()
    return company, user


async def _account(db, company_id, code):
    account = await db.scalar(select(Account).where(
        Account.company_id == company_id, Account.code == code))
    if account is None:
        meta = get_ukrainian_synthetic_account_metadata(
            template_type=ChartOfAccountsTemplateType.GENERAL_291, code=code[:2])
        account = Account(company_id=company_id, code=code, name="Тест " + code,
                          account_type=meta.account_type, normal_balance=meta.normal_balance)
        db.add(account)
        await db.flush()
    return account


async def _open_month(db, company_id, when):
    if not await db.scalar(select(AccountingPeriod.id).where(
        AccountingPeriod.company_id == company_id, AccountingPeriod.year == when.year,
        AccountingPeriod.month == when.month,
    )):
        db.add(AccountingPeriod(company_id=company_id, year=when.year, month=when.month,
                                start_date=when.replace(day=1),
                                end_date=when.replace(day=monthrange(when.year, when.month)[1])))
        await db.flush()


async def post_pair(db, company_id, actor_id, when, debit, credit, amount, *, draft=False):
    """Post one pair through the normal lifecycle. The caller owns the transaction."""
    await _open_month(db, company_id, when)
    dr = await _account(db, company_id, debit)
    cr = await _account(db, company_id, credit)
    entry = JournalEntry(company_id=company_id, entry_date=when, created_by=actor_id,
                         status=JournalEntryStatus.DRAFT, description="SYNTHETIC")
    entry.lines = [
        JournalEntryLine(line_no=1, account_id=dr.id, debit=Decimal(amount), credit=Decimal(0)),
        JournalEntryLine(line_no=2, account_id=cr.id, debit=Decimal(0), credit=Decimal(amount)),
    ]
    db.add(entry)
    await db.flush()
    if draft:
        return entry
    return await post_journal_entry(db, company_id, entry.id)


async def _year(db, company, year=2026):
    return await read_profit_ledger(db, company_id=company.id, start=date(year, 1, 1), end=date(year, 12, 31))


async def test_sales_returns_vat_and_expenses_are_counted_once(profit_db):
    db = profit_db
    company, actor = await seed_profit_company(db)
    other, outsider = await seed_profit_company(db)
    when = date(2026, 3, 31)
    pair = db, company.id, actor.id, when
    await post_pair(db, other.id, outsider.id, when, "361", "702", "1.01")
    await post_pair(*pair, "361", "702", "900.01", draft=True)
    assert await _year(db, company) == dict(income=0, expenses=0, warnings=[], lines=[])
    sale = await post_pair(*pair, "361", "702", "1200.00")
    await post_pair(*pair, "702", "641", "100.00")
    await post_pair(*pair, "702", "643", "100.00")
    await post_pair(*pair, "704", "361", "120.00")
    await post_pair(*pair, "641", "704", "20.00")
    await post_pair(*pair, "902", "281", "600.00")
    await post_pair(*pair, "92", "631", "40.01")
    await post_pair(*pair, "281", "902", "60.00")
    await post_pair(*pair, "98", "641", "57.60")
    await post_pair(*pair, "311", "361", "1080.00")
    report = await _year(db, company)
    assert not report["warnings"]
    assert report["income"] == Decimal("900.00")
    assert report["expenses"] == Decimal("580.01")
    lines = report["lines"]
    assert len(lines) == 8
    assert lines[0]["journal_entry_id"] == sale.id
    assert lines[0]["entry_date"] == "2026-03-31"
    assert [r["amount"] for r in lines] == [
        "1200.00", "-100.00", "-100.00", "-120.00", "20.00", "600.00", "40.01", "-60.00",
    ]
    assert len({r["journal_line_id"] for r in lines}) == len(lines)
    assert json.loads(json.dumps(lines)) == lines
    assert not db.new and not db.dirty
    assert await _year(db, company) == report
    assert (await _year(db, other))["income"] == Decimal("1.01")


async def test_reversal_in_next_year_keeps_original_period(profit_db):
    db = profit_db
    company, actor = await seed_profit_company(db)
    original = await post_pair(db, company.id, actor.id, date(2025, 12, 31), "361", "702", "0.01")
    original_period = await _year(db, company, 2025)
    assert original_period["income"] == Decimal("0.01")
    when = date(2026, 1, 1)
    await _open_month(db, company.id, when)
    opposite = await reverse_journal_entry(db, company.id, original.id, when, actor.id)
    assert (await _year(db, company, 2025)) == original_period
    corrected = await _year(db, company)
    assert not corrected["warnings"] and corrected["income"] == Decimal("-0.01")
    assert corrected["lines"][0]["journal_entry_id"] == opposite.id
    assert corrected["lines"][0]["reversal_of_id"] == original.id


async def test_year_end_and_its_reversal_never_erase_income(profit_db):
    from app.schemas.year_end_closing import YearEndPreviewRequest, YearEndCloseRequest
    from app.services.year_end_closing_service import close_year, preview_year_end, reverse_year_end

    db = profit_db
    company, actor = await seed_profit_company(db)
    cid = company.id
    for month in range(1, 12):
        db.add(AccountingPeriod(company_id=cid, year=2025, month=month,
                                start_date=date(2025, month, 1),
                                end_date=date(2025, month, monthrange(2025, month)[1]),
                                is_locked=True, status="closed"))
    await db.flush()
    await post_pair(db, cid, actor.id, date(2025, 12, 1), "361", "702", "360.00")
    before = await _year(db, company, 2025)
    assert before["income"] == Decimal("360.00") and not before["warnings"]
    args = dict(profit_account_id=(await _account(db, cid, "441")).id,
                loss_account_id=(await _account(db, cid, "442")).id,
                mappings=[dict(source_account_id=(await _account(db, cid, "702")).id,
                               result_account_id=(await _account(db, cid, "791")).id)])
    preview = await preview_year_end(db, cid, 2025, YearEndPreviewRequest(**args))
    closed = await close_year(db, cid, 2025, actor.id, YearEndCloseRequest(
        **args, request_key=uuid4().hex, preview_fingerprint=preview.preview_fingerprint))
    assert closed.journal_entry_id is not None
    assert await _year(db, company, 2025) == before
    await reverse_year_end(db, cid, closed.id, actor.id)
    assert await _year(db, company, 2025) == before


async def test_allocations_must_reconcile_before_using_expense_totals(profit_db):
    db = profit_db
    company, actor = await seed_profit_company(db)
    pair = db, company.id, actor.id, date(2026, 1, 1)
    await post_pair(*pair, "81", "661", "100.01")
    await post_pair(*pair, "91", "81", "100")
    await post_pair(*pair, "902", "91", "60")
    partial = await _year(db, company)
    assert partial["expenses"] == Decimal("60") and len(partial["warnings"]) == 2
    await post_pair(*pair, "92", "81", ".01")
    await post_pair(*pair, "23", "91", "40")
    settled = await _year(db, company)
    assert settled["expenses"] == Decimal("60.01") and not settled["warnings"]


async def test_ambiguous_closing_and_unsupported_income_are_blockers(profit_db):
    db = profit_db
    company, actor = await seed_profit_company(db)
    pair = db, company.id, actor.id, date(2026, 1, 1)
    await post_pair(*pair, "361", "702", "300")
    await post_pair(*pair, "702", "791", "300")
    await post_pair(*pair, "361", "76", "150")
    result = await _year(db, company)
    assert result["income"] == Decimal("300.00") and len(result["warnings"]) == 2
    assert all(r["account_code"] == "702" for r in result["lines"])


async def test_unknown_company_and_other_chart_fail_closed(profit_db):
    db = profit_db
    company = Company(name="Тест 186", chart_of_accounts_template="simplified_186")
    db.add(company)
    await db.flush()
    assert (await _year(db, company))["warnings"]
    other = await read_profit_ledger(db, company_id=-1, start=date(2026, 1, 1), end=date(2026, 1, 31))
    assert other["warnings"] and not other["lines"]
    with pytest.raises(ValueError):
        await read_profit_ledger(db, company_id=company.id, start=date(2026, 2, 1), end=date(2026, 1, 31))
