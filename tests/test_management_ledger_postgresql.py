"""Only synthetic companies, a migrated private database and normal journal operations."""
from datetime import date
from decimal import Decimal
import json
from uuid import uuid4

import pytest

from management_fixtures import _profit_runtime, _management_runtime, management_db
from test_profit_tax_ledger_postgresql import _account, _open_month, post_pair, seed_profit_company
from app.models.company import Company
from app.schemas.year_end_closing import YearEndPreviewRequest, YearEndCloseRequest
from app.services.accounting_reversal import reverse_journal_entry
from app.services.management_ledger import ManagementLedgerError, read_management_ledger
from app.services.profit_tax_ledger import read_profit_ledger
from app.services.year_end_closing_service import close_year, preview_year_end, reverse_year_end


pytestmark = pytest.mark.asyncio
_START = date(2026, 3, 10)
_END = date(2026, 3, 31)


async def _report(db, company, start=_START, end=_END):
    return await read_management_ledger(db, company_id=company.id, start=start, end=end)


async def test_real_gl_only_signed_amounts_tax_separation_dates_tenants_and_drafts(management_db):
    db = management_db
    company, actor = await seed_profit_company(db)
    other, owner = await seed_profit_company(db)
    await post_pair(db, other.id, owner.id, _START, "361", "702", "8549.67")
    await post_pair(db, other.id, owner.id, _START, "361", "702", "100", draft=True)
    await post_pair(db, company.id, actor.id, date(2026, 3, 9), "361", "702", "42.00")
    pair = db, company.id, actor.id, _START
    await post_pair(*pair, "361", "702", "999.99", draft=True)
    assert await _report(db, company) == dict(lines=[], warnings=[], draft_count=1)
    sale = await post_pair(*pair, "361", "702", "1200.00")
    await post_pair(*pair, "702", "641", "100.00")
    await post_pair(*pair, "702", "643", "100.00")
    await post_pair(*pair, "704", "361", "120.00")
    await post_pair(*pair, "641", "704", "20.00")
    await post_pair(*pair, "902", "281", "600.00")
    await post_pair(*pair, "281", "902", "60.00")
    await post_pair(*pair, "92", "631", "40.01")
    await post_pair(*pair, "311", "361", "1080.00")
    await post_pair(db, company.id, actor.id, _END, "98", "641", "57.60")
    report = await _report(db, company)
    assert report["warnings"] == [] and report["draft_count"] == 1
    lines = report["lines"]
    assert lines[0]["journal_entry_id"] == sale.id
    assert lines[0]["entry_date"] == _START.isoformat() and lines[-1]["entry_date"] == _END.isoformat()
    assert [r["amount"] for r in lines] == [
        "1200.00", "-100.00", "-100.00", "-120.00", "20.00", "600.00", "-60.00", "40.01", "57.60"]
    assert [r["category"] for r in lines] == ["revenue"] * 5 + ["cogs"] * 2 + ["administrative", "profit_tax"]
    assert len({r["journal_line_id"] for r in lines}) == len(lines)
    assert all(not r["sources"] and "description" not in r and "created_by" not in r for r in lines)
    assert json.loads(json.dumps(report)) == report
    tax = await read_profit_ledger(db, company_id=company.id, start=_START, end=_END)
    assert not tax["warnings"] and [r["journal_line_id"] for r in tax["lines"]] == [
        r["journal_line_id"] for r in lines if r["category"] != "profit_tax"]
    assert tax["income"] - tax["expenses"] == Decimal("319.99")
    assert await _report(db, company) == report
    assert not db.new and not db.dirty
    assert (await _report(db, other))["lines"][0]["amount"] == "8549.67"


async def test_cross_year_reversal_identifies_actual_original_row(management_db):
    db = management_db
    company, actor = await seed_profit_company(db)
    day, next_day = date(2025, 12, 31), date(2026, 1, 1)
    first = await post_pair(db, company.id, actor.id, day, "93", "631", "80.05")
    previous = await _report(db, company, day, day)
    await _open_month(db, company.id, next_day)
    opposite = await reverse_journal_entry(db, company.id, first.id, next_day, actor.id)
    assert await _report(db, company, day, day) == previous
    both = await _report(db, company, day, next_day)
    assert not both["warnings"] and both["draft_count"] == 0
    a, b = both["lines"]
    assert a["category"] == b["category"] == "selling"
    assert b["journal_entry_id"] == opposite.id and b["reversal_of_id"] == first.id
    assert b["original_line_id"] == a["journal_line_id"] and a["original_line_id"] is None
    assert a["amount"] == "80.05" and b["amount"] == "-80.05"
    assert (await _report(db, company, next_day, next_day))["lines"] == [b]


async def test_transit_partial_reconciliation_unsupported_and_manual_close(management_db):
    db = management_db
    company, actor = await seed_profit_company(db)
    pair = db, company.id, actor.id, _START
    await post_pair(*pair, "81", "661", "100.01")
    await post_pair(*pair, "91", "81", "100.00")
    await post_pair(*pair, "902", "91", "60.00")
    partial = await _report(db, company)
    assert [r["amount"] for r in partial["lines"]] == ["60.00"] and len(partial["warnings"]) == 2
    await post_pair(*pair, "92", "81", "0.01")
    await post_pair(*pair, "23", "91", "40")
    settled = await _report(db, company)
    assert [r["amount"] for r in settled["lines"]] == ["60.00", "0.01"] and not settled["warnings"]
    await post_pair(*pair, "791", "902", "60")
    await post_pair(*pair, "361", "76", "50")
    review = await _report(db, company)
    assert review["lines"] == settled["lines"] and len(review["warnings"]) == 2


async def test_close_and_reopen_do_not_hide_turnover(management_db):
    from app.models.accounting_period import AccountingPeriod
    from calendar import monthrange

    db = management_db
    company, actor = await seed_profit_company(db)
    day = date(2025, 12, 31)
    for m in range(1, 12):
        db.add(AccountingPeriod(company_id=company.id, year=2025, month=m, status="closed", is_locked=True,
                                start_date=date(2025, m, 1), end_date=date(2025, m, monthrange(2025, m)[1])))
    await db.flush()
    await post_pair(db, company.id, actor.id, day, "361", "702", "360.00")
    original = await _report(db, company, day, day)
    assert len(original["lines"]) == 1 and not original["warnings"]
    ids = {code: (await _account(db, company.id, code)).id for code in ("441", "442", "702", "791")}
    params = dict(profit_account_id=ids["441"], loss_account_id=ids["442"],
                  mappings=[dict(source_account_id=ids["702"], result_account_id=ids["791"])])
    preview = await preview_year_end(db, company.id, 2025, YearEndPreviewRequest(**params))
    closed = await close_year(db, company.id, 2025, actor.id, YearEndCloseRequest(
        **params, request_key=uuid4().hex, preview_fingerprint=preview.preview_fingerprint))
    assert closed.journal_entry_id and await _report(db, company, day, day) == original
    await reverse_year_end(db, company.id, closed.id, actor.id)
    assert await _report(db, company, day, day) == original


async def test_unsupported_chart_inactive_company_empty_month_and_bad_range(management_db):
    db = management_db
    active, _ = await seed_profit_company(db)
    simplified = Company(name="Тест 186", chart_of_accounts_template="simplified_186")
    inactive = Company(name="Тест зупинено", is_active=False)
    db.add_all((simplified, inactive))
    await db.flush()
    for company in (inactive, simplified):
        with pytest.raises(ManagementLedgerError):
            await _report(db, company)
    with pytest.raises(ManagementLedgerError):
        await _report(db, active, _END, _START)
    assert (await _report(db, active))["warnings"]
    await _open_month(db, active.id, _START)
    assert await _report(db, active) == dict(lines=[], warnings=[], draft_count=0)
    assert (await _report(db, active, date(2026, 1, 1), _START))["warnings"]


async def test_tax_reversal_and_replacement_are_signed_below_pretax(management_db):
    db = management_db
    company, actor = await seed_profit_company(db)
    pair = db, company.id, actor.id, _START
    await post_pair(*pair, "361", "702", "500.00")
    first = await post_pair(*pair, "98", "641", "90.00")
    await reverse_journal_entry(db, company.id, first.id, _END, actor.id)
    await post_pair(db, company.id, actor.id, _END, "98", "641", "72.00")
    # Payment only clears a liability, never a further management expense.
    await post_pair(db, company.id, actor.id, _END, "641", "311", "35.00")
    report = await _report(db, company)
    assert not report["warnings"] and report["draft_count"] == 0
    revenue, original, reversal, revised = report["lines"]
    assert revenue["amount"] == "500.00"
    assert all(r["category"] == "profit_tax" and r["kind"] == "expenses"
               for r in (original, reversal, revised))
    assert [r["amount"] for r in (original, reversal, revised)] == ["90.00", "-90.00", "72.00"]
    assert original["journal_line_id"] == reversal["original_line_id"]
    assert reversal["credit"] == "90.00" and reversal["debit"] == "0.00"
    assert sum(Decimal(r["amount"]) for r in report["lines"] if r["kind"] == "expenses") == Decimal("72")
