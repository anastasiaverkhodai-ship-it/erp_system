"""Only disposable, migrated PostgreSQL. All balances and confirmations are synthetic."""
from datetime import date
from decimal import Decimal as D
import json
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from treasury_fixtures import _profit_runtime, _management_runtime, _treasury_runtime, treasury_db
from test_profit_tax_ledger_postgresql import _account, _open_month, post_pair, seed_profit_company

from app.models.account import Account
from app.models.bank_account import BankAccount
from app.models.bank_statement import BankStatement
from app.models.bank_statement_line import BankStatementLine
from app.models.bank_statement_reconciliation import BankStatementReconciliation
from app.models.cash_desk import CashDesk
from app.models.counterparty import Counterparty
from app.models.payroll_disbursement import CashDeskOpeningEvidence, CashDeskOpeningReview
from app.services.accounting_reversal import reverse_journal_entry
from app.services.bank_statement_reconciliation_service import (
    create_bank_statement_reconciliation, reverse_bank_statement_reconciliation,
)
from app.services.payment_lifecycle_service import create_payment_draft, confirm_payment
from app.services.treasury_sources import read_position


pytestmark = pytest.mark.asyncio
DAY = date(2026, 3, 21)
NEXT = date(2026, 3, 22)


async def _add(db, row):
    db.add(row)
    await db.flush()
    return row


async def _bank(db, c, code="311", currency="UAH", active=True):
    gl = await _account(db, c.id, code)
    return await _add(db, BankAccount(company_id=c.id, accounting_account_id=gl.id, is_active=active,
        name="Тестовий рахунок", account_number="PRIVATE" + uuid4().hex, currency_code=currency))


async def _line(db, c, bank, amount, day=DAY):
    statement = await _add(db, BankStatement(company_id=c.id, bank_account_id=bank.id,
        statement_date=day, external_id="PRIVATE" + uuid4().hex))
    return await _add(db, BankStatementLine(company_id=c.id, bank_account_id=bank.id,
        bank_statement_id=statement.id, external_line_id="PRIVATE", currency_code="UAH",
        transaction_date=day, amount=D(amount), counterparty_name="PRIVATE",
        description="PRIVATE", raw_payload="PRIVATE"))


async def _match(db, c, u, line, payment, amount):
    return await create_bank_statement_reconciliation(db, company_id=c.id,
        bank_statement_line_id=line.id, payment_id=payment.id, matched_amount=D(amount),
        currency_code="UAH", created_by=u.id)


async def test_cutoff_currency_tenant_and_reversal(treasury_db):
    db = treasury_db
    c, u = await seed_profit_company(db)
    other, owner = await seed_profit_company(db)
    bank = await _bank(db, c)
    await _bank(db, c, "312", "USD")
    other_bank = await _bank(db, other)
    await _line(db, other, other_bank, "9000")
    await post_pair(db, other.id, owner.id, DAY, "311", "361", "9000")
    before = await read_position(db, c.id, DAY)
    assert before["warnings"] and not before["reconciliation"]["lines"]
    assert len(before["resources"]) == 1 and before["resources"][0]["id"] == bank.id
    assert before["resources"][0]["balance"] is None and before["resources"][0]["blocked"]
    posted = await post_pair(db, c.id, u.id, DAY, "311", "361", "147.02")
    await post_pair(db, c.id, u.id, DAY, "311", "361", "200", draft=True)
    await _line(db, c, bank, "-5", NEXT)
    await reverse_journal_entry(db, c.id, posted.id, NEXT, u.id)
    dated = await read_position(db, c.id, DAY)
    assert dated["resources"][0]["balance"] == "147.02" and not dated["resources"][0]["blocked"]
    assert not dated["reconciliation"]["lines"]
    current = await read_position(db, c.id, NEXT)
    assert current["resources"][0]["balance"] == "0.00"
    assert current["reconciliation"]["lines"][0]["unmatched_amount"] == "-5.00"
    assert "PRIVATE" not in json.dumps(current)


async def test_shared_even_inactive_does_not_duplicate_a_gl_balance(treasury_db):
    db = treasury_db
    c, u = await seed_profit_company(db)
    await _bank(db, c)
    await _bank(db, c, active=False)
    await _bank(db, c, "315")
    await post_pair(db, c.id, u.id, DAY, "311", "361", "4500")
    await post_pair(db, c.id, u.id, DAY, "315", "361", "7")
    rows = (await read_position(db, c.id, DAY))["resources"]
    assert len(rows) == 2 and all(r["blocked"] and r["balance"] is None for r in rows)


async def test_separate_cash_review_and_zero_are_required(treasury_db):
    db = treasury_db
    c, u = await seed_profit_company(db)
    _, reviewer = await seed_profit_company(db)
    account = await _account(db, c.id, "301")
    desk = await _add(db, CashDesk(company_id=c.id, name="Каса", code="01",
                                   accounting_account_id=account.id, currency_code="UAH"))

    async def resource():
        return (await read_position(db, c.id, DAY))["resources"][0]

    assert (await resource())["blocked"]
    evidence = await _add(db, CashDeskOpeningEvidence(company_id=c.id, cash_desk_id=desk.id, effective_date=DAY,
        declared_amount=D(0), currency_code="UAH", evidence_reference="SYNTHETIC", attested_by=u.id))
    assert (await resource())["balance"] is None
    await _add(db, CashDeskOpeningReview(company_id=c.id, opening_evidence_id=evidence.id,
        reviewed_by=reviewer.id, review_reference="SYNTHETIC TEST ONLY"))
    reviewed = await resource()
    assert reviewed["balance"] == "0.00" and not reviewed["blocked"]
    assert (await read_position(db, c.id, date(2026, 3, 20)))["resources"][0]["blocked"]


async def test_real_partial_reconciliation_reversal_and_ambiguity(treasury_db):
    db = treasury_db
    c, u = await seed_profit_company(db)
    bank = await _bank(db, c)
    party = await _add(db, Counterparty(company_id=c.id, name="PRIVATE"))
    await _add(db, Account(company_id=c.id, name="Отримані аванси", code="681",
                           account_type="liability", normal_balance="credit", is_system=True))
    await _open_month(db, c.id, DAY)
    payment = await create_payment_draft(db, company_id=c.id, counterparty_id=party.id,
        contract_id=None, number="PRIVATE", direction="incoming", payment_date=DAY,
        currency_code="UAH", amount=D("100.01"), created_by=u.id, bank_account_id=bank.id)
    await confirm_payment(db, company_id=c.id, payment_id=payment.id, confirmed_by=u.id)
    a = await _line(db, c, bank, "100.01")
    b = await _line(db, c, bank, "100.01")

    async def control():
        data = await read_position(db, c.id, DAY)
        assert data["resources"][0]["balance"] == "100.01"
        assert "PRIVATE" not in json.dumps(data)
        return data["reconciliation"]

    initial = await control()
    assert [r["status"] for r in initial["lines"]] == ["ambiguous", "ambiguous"]
    assert all(r["candidate_ids"] == [payment.id] for r in initial["lines"])
    match = await _match(db, c, u, a, payment, "20.01")
    partial = await control()
    assert partial["lines"][0]["status"] == "partial"
    assert partial["lines"][0]["unmatched_amount"] == "80.00"
    assert partial["unmatched_payments"][0]["unmatched_amount"] == "80.00"
    await reverse_bank_statement_reconciliation(db, company_id=c.id,
        reconciliation_id=match.id, reversed_by=u.id)
    undone = await control()
    assert undone["lines"][0]["status"] == "reversed"
    assert undone["unmatched_payments"][0]["unmatched_amount"] == "100.01"
    await _match(db, c, u, b, payment, "100.01")
    end = await control()
    assert end["matched_count"] == 1 and end["unresolved_count"] == 1
    assert end["lines"][1]["status"] == "matched" and not end["unmatched_payments"]
    assert await control() == end
    assert await db.scalar(select(func.count(BankStatementReconciliation.id)).where(
        BankStatementReconciliation.company_id == c.id)) == 3


async def test_real_reviewed_cash_receipt_and_dated_reversal(treasury_db):
    from datetime import datetime, timedelta, timezone
    from app.services.payment_lifecycle_service import cancel_payment

    db = treasury_db
    c, u = await seed_profit_company(db)
    _, reviewer = await seed_profit_company(db)
    from unittest.mock import patch
    from zoneinfo import ZoneInfo
    # At local midnight the preceding UTC date must still show the old balance.
    today = date(2026, 4, 1)
    midnight = datetime(2026, 4, 1, 0, 1, tzinfo=ZoneInfo("Europe/Kyiv")).astimezone(timezone.utc)
    yesterday = today - timedelta(days=1)
    for offset in range(3):
        await _open_month(db, c.id, yesterday + timedelta(days=offset))
    account = await _account(db, c.id, "301")
    await _add(db, Account(company_id=c.id, name="Отримані аванси", code="681",
                           account_type="liability", normal_balance="credit", is_system=True))
    desk = await _add(db, CashDesk(company_id=c.id, name="Каса", code="01",
                                   accounting_account_id=account.id, currency_code="UAH"))
    evidence = await _add(db, CashDeskOpeningEvidence(company_id=c.id, cash_desk_id=desk.id, effective_date=yesterday,
        declared_amount=D(0), currency_code="UAH", evidence_reference="SYNTHETIC", attested_by=u.id))
    await _add(db, CashDeskOpeningReview(company_id=c.id, opening_evidence_id=evidence.id,
        reviewed_by=reviewer.id, review_reference="SYNTHETIC TEST ONLY"))
    party = await _add(db, Counterparty(company_id=c.id, name="PRIVATE"))
    payment = await create_payment_draft(db, company_id=c.id, counterparty_id=party.id, contract_id=None,
        number="CASH-01", direction="incoming", payment_date=yesterday, currency_code="UAH",
        amount=D("800.06"), created_by=u.id, cash_desk_id=desk.id)
    with patch("app.services.payment_lifecycle_service.datetime") as clock:
        clock.now.return_value = midnight - timedelta(hours=2)
        await confirm_payment(db, company_id=c.id, payment_id=payment.id, confirmed_by=u.id)
    before = await read_position(db, c.id, yesterday)
    assert before["resources"][0]["balance"] == "800.06" and not before["resources"][0]["blocked"]
    with patch("app.services.payment_lifecycle_service.datetime") as clock:
        clock.now.return_value = midnight
        cancelled = await cancel_payment(db, company_id=c.id, payment_id=payment.id, cancelled_by=u.id)
    assert cancelled.cancelled_at == midnight and cancelled.cancelled_at.date() == yesterday
    assert cancelled.cancellation_entry_date == today
    current = await read_position(db, c.id, today)
    assert current["resources"][0]["balance"] == "0.00" and not current["resources"][0]["blocked"]
    assert before == await read_position(db, c.id, yesterday)
