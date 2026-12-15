"""23.3 / 23.5. Real payroll, bank postings and treasury on a disposable migrated cluster."""
import asyncio
import json
import os
from datetime import date
from decimal import Decimal as D
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.models.account import Account
from app.models.journal_entry import JournalEntry as Entry
from app.models.journal_entry_line import JournalEntryLine as Leg
from app.models.payroll_paid_income import PayrollPaidIncome as Income
from app.services.accounting_reversal import AccountingReversalError
from app.services.payroll_bank_batch_service import BatchError, post_payroll_bank_batch, reverse_payroll_bank_batch
from app.services.payroll_cross_calculation_posting import post_cross_calculation_payments
from app.services.payroll_disbursement_service import (
    PayrollDisbursementSourceStateError, reverse_payroll_disbursement_journal,
)
from app.services.payroll_register_service import get_payroll_register
from app.services.treasury_sources import read_position
from tests.hr.payroll_migrated_evidence_fixtures import migrated_evidence_context, require_private_socket
from test_profit_tax_ledger_postgresql import post_pair
from test_treasury_sources_postgresql import _line

pytestmark = pytest.mark.asyncio
BEFORE = date(2026, 11, 9)
PAID = date(2026, 11, 10)
CORRECTED = date(2026, 11, 11)


@pytest_asyncio.fixture
async def sessions(monkeypatch):
    # The original HR fixtures also import their sibling modules by short name.
    monkeypatch.syspath_prepend(str(Path(__file__).parent / "hr"))
    require_private_socket(make_url(os.environ["DATABASE_URL"]), make_url(os.environ["ERP_TEST_OBSERVER_DATABASE_URL"]))
    async with migrated_evidence_context("bank_batch") as engine:
        yield async_sessionmaker(engine, expire_on_commit=False)


async def counts(db, cid):
    from tests.hr.test_phase13_cross_calculation_real_postgresql import _counts
    return await _counts(db, cid)


async def seed(db):
    from tests.hr.test_phase13_cross_calculation_real_postgresql import _create_real_sources, _fixture_module

    company, user, employee, bank, calcs = await _create_real_sources(db, _fixture_module())
    for calc, day in zip(calcs, (date(2026, 9, 30), date(2026, 10, 31)), strict=True):
        journal = (await db.execute(select(Entry).where(
            Entry.company_id == company.id, Entry.payroll_calculation_id == calc.id,
        ))).scalar_one()
        assert journal.entry_date == day and journal.status == "posted"
        assert await journals(db, company.id, journal.id) == [
            ("64", 0, 500), ("64", 0, 1800), ("65", 0, 2200), ("66", 0, 7700),
            ("92", 2200, 0), ("92", 10000, 0),
        ]
    await post_pair(db, company.id, user.id, BEFORE, "311", "361", "10000.00")
    args = dict(company_id=company.id, employee_id=employee.id, bank_account_id=bank.id,
                cash_desk_id=None, payment_date=PAID, created_by=user.id, request_key="salary-p23",
                items=[dict(payroll_calculation_id=calc.id, amount=amount)
                       for calc, amount in zip(calcs, ("1000.01", "1999.99"), strict=True)])
    return company, bank, calcs, args


async def register(db, company, calcs, paid):
    for calc, value in zip(calcs, paid, strict=True):
        report = await get_payroll_register(db, company_id=company.id, payroll_period_id=calc.payroll_period_id)
        row, = report.rows
        assert report.complete and not row.issues and row.accrual_status == "posted"
        assert row.gross_amount == D("10000") and row.employee_withholding_amount == D("2300")
        assert row.employer_contribution_amount == D("2200") and row.net_amount == D("7700")
        assert row.paid_amount == D(value)
        assert row.recognized_balance == row.available_to_pay == D("7700") - D(value)


async def position(db, company, bank, day, balance, state=None):
    data = await read_position(db, company.id, day)
    resource, = data["resources"]
    assert resource["id"] == bank.id and not resource["blocked"], resource
    assert resource["balance"] == balance
    recon = data["reconciliation"]
    if state is None:
        assert not recon["lines"]
    else:
        row, = recon["lines"]
        assert row["status"] == state and not row["candidate_ids"] and not row["warnings"], row
        assert row["unmatched_amount"] == ("0.00" if state == "payroll" else "-3000.00")
        assert recon["matched_count"] == int(state == "payroll")
        assert recon["unresolved_count"] == int(state != "payroll")
    assert not recon["unmatched_payments"]
    text = json.dumps(data)
    assert all(name not in text for name in ("employee_id", "payment_iban", "PRIVATE", "salary-p23"))


async def journals(db, cid, jid):
    statement = select(Account.code, Leg.debit, Leg.credit).join_from(
        Leg, Account, Account.id == Leg.account_id
    ).join(Entry, Entry.id == Leg.journal_entry_id).where(
        Entry.company_id == cid, Entry.id == jid, Account.company_id == cid)
    return sorted((await db.execute(statement)).all())


async def snapshots(db, cid):
    return dict((await db.execute(select(Income.payroll_disbursement_id, Income.snapshot_json)
                                  .where(Income.company_id == cid))).all())


async def test_two_periods_one_bank_line_and_partial_reversal(sessions):
    async with sessions() as db:
        company, bank, calcs, args = await seed(db)
        cid, uid = company.id, args["created_by"]
        await register(db, company, calcs, ("0", "0"))
        await position(db, company, bank, BEFORE, "10000.00")
        result = await post_cross_calculation_payments(db, **args)
        assert result["amount"] == "3000.00" and result["official_generation"] == "BLOCKED"
        parts = result["components"]
        ids = [p["payroll_disbursement_id"] for p in parts]
        for part in parts:
            n = D(part["amount"])
            assert await journals(db, cid, part["journal_entry_id"]) == [("311", 0, n), ("66", n, 0)]
        await register(db, company, calcs, ("1000.01", "1999.99"))
        original_income = await snapshots(db, cid)
        assert set(original_income) == set(ids)
        line = await _line(db, company, bank, "-3000.00", PAID)
        match = dict(company_id=cid, employee_id=args["employee_id"], bank_statement_line_id=line.id,
                     payroll_disbursement_ids=ids, created_by=uid, request_key="match-p23")
        await position(db, company, bank, PAID, "7000.00", "unmatched")
        batch = await post_payroll_bank_batch(db, **match)
        assert batch["status"] == "POSTED" and batch["new_journals_created"] == 0
        await db.commit()

    async with sessions() as db:
        replay = await post_cross_calculation_payments(db, **{**args, "items": list(reversed(args["items"]))})
        assert replay == result
        assert await post_payroll_bank_batch(db, **match) == batch
        assert await counts(db, cid) == (2, 2, 2)
        await position(db, company, bank, PAID, "7000.00", "payroll")
        reversal = dict(company_id=cid, payroll_disbursement_id=ids[0], reversal_date=CORRECTED, reversed_by=uid)
        with pytest.raises(AccountingReversalError, match="Unmatch"):
            async with db.begin_nested():
                await reverse_payroll_disbursement_journal(db, **reversal)
        await position(db, company, bank, CORRECTED, "7000.00", "payroll")
        released = await reverse_payroll_bank_batch(db, company_id=cid, batch_id=batch["batch_id"], reversed_by=uid)
        assert released["status"] == "REVERSED"
        assert await post_payroll_bank_batch(db, **match) == released
        await position(db, company, bank, CORRECTED, "7000.00", "reversed")
        undo = await reverse_payroll_disbursement_journal(db, **reversal)
        assert undo.reversal_of_id == parts[0]["journal_entry_id"]
        assert await journals(db, cid, undo.id) == [("311", D("1000.01"), 0), ("66", 0, D("1000.01"))]
        await db.commit()

    async with sessions() as db:
        await position(db, company, bank, BEFORE, "10000.00")
        await position(db, company, bank, PAID, "7000.00", "reversed")
        await position(db, company, bank, CORRECTED, "8000.01", "reversed")
        await register(db, company, calcs, ("0", "1999.99"))
        assert await snapshots(db, cid) == original_income
        with pytest.raises(BatchError):
            await post_payroll_bank_batch(db, **{**match, "request_key": "new-key"})
        with pytest.raises(PayrollDisbursementSourceStateError):
            await post_cross_calculation_payments(db, **args)
        assert await counts(db, cid) == (2, 2, 2)
        await position(db, company, bank, CORRECTED, "8000.01", "reversed")


async def test_atomic_overpayment_and_mismatched_bank_line(sessions):
    async with sessions() as db:
        company, bank, calcs, args = await seed(db)
        items = [args["items"][0], dict(args["items"][1], amount="7700.01")]
        with pytest.raises(PayrollDisbursementSourceStateError, match="exceeds"):
            await post_cross_calculation_payments(db, **{**args, "items": items})
        assert await counts(db, company.id) == (0, 0, 0)
        await register(db, company, calcs, ("0", "0"))
        await position(db, company, bank, PAID, "10000.00")
        result = await post_cross_calculation_payments(db, **args)
        wrong = await _line(db, company, bank, "-2999.99", PAID)
        with pytest.raises(BatchError, match="total"):
            await post_payroll_bank_batch(db, company_id=company.id, employee_id=args["employee_id"],
                bank_statement_line_id=wrong.id, created_by=args["created_by"], request_key="mismatch",
                payroll_disbursement_ids=[p["payroll_disbursement_id"] for p in result["components"]])
        data = await read_position(db, company.id, PAID)
        row, = data["reconciliation"]["lines"]
        assert row["status"] == "unmatched" and row["unmatched_amount"] == "-2999.99"
        assert data["resources"][0]["balance"] == "7000.00"
        assert await counts(db, company.id) == (2, 2, 2)


async def test_concurrent_retries_and_changed_amount(sessions):
    async with sessions.begin() as db:
        company, bank, calcs, args = await seed(db)

    async def request(items):
        async with sessions.begin() as db:
            return await post_cross_calculation_payments(db, **dict(args, items=items))

    first, second = await asyncio.gather(request(args["items"]), request(args["items"][::-1]))
    assert first == second and first["amount"] == "3000.00"
    with pytest.raises(PayrollDisbursementSourceStateError, match="different"):
        await request([args["items"][0], dict(args["items"][1], amount="2000.00")])
    async with sessions() as db:
        assert await counts(db, company.id) == (2, 2, 2)
        await register(db, company, calcs, ("1000.01", "1999.99"))
        await position(db, company, bank, PAID, "7000.00")
