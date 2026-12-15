"""24.3. Follow one employer's bank balances through payroll, FX and corrections."""
from datetime import date
from decimal import Decimal as D

import pytest
from sqlalchemy import select

from app.models.bank_account import BankAccount
from app.models.fx import FxEvent
from app.models.journal_entry import JournalEntry as Journal
from app.models.user import User
from app.services.payroll_bank_batch_service import post_payroll_bank_batch, reverse_payroll_bank_batch
from app.services.payroll_cross_calculation_posting import post_cross_calculation_payments
from app.services.payroll_disbursement_service import (
    PayrollDisbursementSourceStateError, reverse_payroll_disbursement_journal,
)
from app.services.treasury_sources import read_position
from fx_fixtures import fx_feed
from phase24_finance_fixtures import finance_sessions
from test_fx_postgresql import FULL, book, call, client_for, operation, summary
from test_phase23_payroll_postgresql import (
    BEFORE, PAID, counts, journals, position, register, seed, sessions, snapshots,
)
from test_profit_tax_ledger_postgresql import _account, _open_month
from test_profit_tax_postgresql import rights
from test_reports_postgresql import query, read
from test_treasury_sources_postgresql import _line


pytestmark = pytest.mark.asyncio
EXCHANGE = date(2026, 11, 12)
BALANCE = date(2026, 11, 30)
UNDO = date(2026, 12, 1)


async def _reconcile(db, client, company, bank, day, local, equivalent, incoming, state):
    await position(db, company, bank, day, local, state)
    treasury = await read_position(db, company.id, day)
    assert "Валютні джерела виключено з гривневого залишку." in treasury["warnings"]
    view = await call(client, "report", dict(day=day.isoformat()))
    assert not view["warnings"]
    usd = summary(view)
    assert (usd["bank"], usd["bank_uah"]) == ("100.00", equivalent)
    assert D(usd["unrealized"]) == D(usd["cash_effect"]) == D(equivalent) - 4200
    report = await read(client, company, query("cash", BEFORE, day))
    opening, received, paid, closing = [D(m["value"]) for m in report["metrics"]]
    assert (opening, received, paid) == (0, D(incoming), 3000)
    assert closing == D(local) + D(equivalent)
    assert sum(D(row["values"]["transfer"]) for row in report["rows"]) == D(equivalent) - 4200
    assert closing == received - paid + D(usd["cash_effect"])
    return usd, report


@pytest.mark.parametrize("rate,equivalent,dr,cr", [
    ("43.0000", "4300.00", "312", "714"),
    ("41.0000", "4100.00", "945", "312"),
])
async def test_company_payroll_currency_and_dated_corrections(finance_sessions, fx_feed, rate, equivalent, dr, cr):
    fx_feed["USD", EXCHANGE.isoformat()] = "42.0000"
    fx_feed["USD", BALANCE.isoformat()] = rate
    async with finance_sessions() as db:
        company, local, calculations, args = await seed(db)
        cid, uid = company.id, args["created_by"]
        actor = await db.get(User, uid)
        await rights(db, company, actor, (*FULL, "accounts.read", "documents.read"))
        await _open_month(db, cid, UNDO)
        for code in ("714", "945"):
            await _account(db, cid, code)
        bank = BankAccount(company_id=cid, name="Тестовий рахунок USD", account_number=f"TEST-{cid}",
                           accounting_account_id=(await _account(db, cid, "312")).id, currency_code="USD")
        db.add(bank)
        await db.flush()
        await position(db, company, local, BEFORE, "10000.00")
        await register(db, company, calculations, ("0", "0"))
        excessive = [args["items"][0], dict(args["items"][1], amount="7700.01")]
        with pytest.raises(PayrollDisbursementSourceStateError, match="exceeds"):
            async with db.begin_nested():
                await post_cross_calculation_payments(db, **dict(args, items=excessive))
        assert await counts(db, cid) == (0, 0, 0)
        result = await post_cross_calculation_payments(db, **args)
        assert result["amount"] == "3000.00" and result["official_generation"] == "BLOCKED"
        parts = result["components"]
        for part in parts:
            n = D(part["amount"])
            assert await journals(db, cid, part["journal_entry_id"]) == [("311", 0, n), ("66", n, 0)]
        ids = [part["payroll_disbursement_id"] for part in parts]
        line = await _line(db, company, local, "-3000.00", PAID)
        batch = await post_payroll_bank_batch(db, company_id=cid, employee_id=args["employee_id"],
            bank_statement_line_id=line.id, payroll_disbursement_ids=ids, created_by=uid, request_key="salary-24")
        assert batch["status"] == "POSTED" and batch["new_journals_created"] == 0
        saved = await snapshots(db, cid)
        await db.commit()

    async with finance_sessions() as db, client_for(db, company, actor) as client:
        assert await post_cross_calculation_payments(db, **args) == result
        await register(db, company, calculations, ("1000.01", "1999.99"))
        await position(db, company, local, PAID, "7000.00", "payroll")
        await db.commit()
        banks = dict(bank_id=bank.id, uah_bank_id=local.id)
        # 7,014 UAH would fit the balance before payroll, but not after the payout.
        await call(client, "preview", operation("buy", EXCHANGE.isoformat(), amount="167.00",
                                                actual_uah="7014.00", **banks), 409)
        assert not await db.scalar(select(FxEvent.id).where(FxEvent.company_id == cid))
        purchase = operation("buy", EXCHANGE.isoformat(), amount="100.00", actual_uah="4200.00", **banks)
        paid, preview = await book(client, purchase)
        assert await call(client, "post", dict(purchase, hash=preview["hash"])) == paid
        assert await journals(db, cid, paid["journal_id"]) == [("311", 0, 4200), ("312", 4200, 0)]
        await _reconcile(db, client, company, local, EXCHANGE, "2800.00", "4200.00", "10000", "payroll")
        valuation, _ = await book(client, operation("revalue", BALANCE.isoformat()))
        assert await journals(db, cid, valuation["journal_id"]) == sorted([(dr, 100, 0), (cr, 0, 100)])
        await call(client, "preview", operation("revalue", BALANCE.isoformat()), 409)
        await call(client, "preview", operation("reverse", UNDO.isoformat(), event_id=paid["id"]), 409)
        november = await _reconcile(db, client, company, local, BALANCE, "2800.00", equivalent, "10000", "payroll")
        reversal, _ = await book(client, operation("reverse", UNDO.isoformat(), event_id=valuation["id"]))
        assert (await db.get(Journal, reversal["journal_id"])).reversal_of_id == valuation["journal_id"]
        assert await journals(db, cid, reversal["journal_id"]) == sorted([(dr, 0, 100), (cr, 100, 0)])
        await _reconcile(db, client, company, local, UNDO, "2800.00", "4200.00", "10000", "payroll")
        await reverse_payroll_bank_batch(db, company_id=cid, batch_id=batch["batch_id"], reversed_by=uid)
        undo = await reverse_payroll_disbursement_journal(db, company_id=cid, payroll_disbursement_id=ids[0],
                                                           reversal_date=UNDO, reversed_by=uid)
        assert undo.reversal_of_id == parts[0]["journal_entry_id"]
        assert await journals(db, cid, undo.id) == [("311", D("1000.01"), 0), ("66", 0, D("1000.01"))]
        await db.commit()

    async with finance_sessions() as db, client_for(db, company, actor) as client:
        await register(db, company, calculations, ("0", "1999.99"))
        assert await snapshots(db, cid) == saved
        assert await counts(db, cid) == (2, 2, 2)
        assert await _reconcile(db, client, company, local, BALANCE, "2800.00", equivalent, "10000", "reversed") == november
        await _reconcile(db, client, company, local, UNDO, "3800.01", "4200.00", "11000.01", "reversed")
