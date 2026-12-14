"""Supplier debt, bank currency, UAH entries and both reporting ledgers in one private cluster."""
from collections import defaultdict
from datetime import date
from decimal import Decimal as D

import pytest
from sqlalchemy import func, select

from app.models.account import Account
from app.models.bank_account import BankAccount
from app.models.fx import FxEvent
from app.models.journal_entry import JournalEntry as Journal
from app.models.journal_entry_line import JournalEntryLine as Line
from app.services.management_ledger import read_management_ledger
from app.services.profit_tax_ledger import read_profit_ledger
from fx_fixtures import _profit_runtime, _management_runtime, _treasury_runtime, _fx_runtime, treasury_db, fx_db, fx_feed
from test_fx_postgresql import END, NEXT, book, call, client_for, operation, seed_fx, summary


pytestmark = pytest.mark.asyncio


async def _expense(db, cid):
    return await db.scalar(select(Account.id).where(Account.company_id == cid, Account.code == "92"))


async def _eur(db, cid):
    return await db.scalar(select(BankAccount.id).where(
        BankAccount.company_id == cid, BankAccount.currency_code == "EUR"))


async def _check_january(db, cid, expected, income, expenses):
    period = dict(company_id=cid, start=date(2025, 1, 1), end=date.fromisoformat(END))
    tax = await read_profit_ledger(db, **period)
    management = await read_management_ledger(db, **period)
    assert not tax["warnings"] and not management["warnings"] and management["draft_count"] == 0
    assert (tax["income"], tax["expenses"]) == (D(income), D(expenses))
    sums = defaultdict(D)
    for row in management["lines"]:
        sums[row["account_code"]] += D(row["amount"])
    assert dict(sums) == {code: D(value) for code, value in expected.items()}

    def signature(report):
        return sorted((x["journal_entry_id"], x["journal_line_id"], x["account_code"],
                       x["kind"], x["amount"]) for x in report["lines"])

    assert signature(tax) == signature(management)
    assert len({line["journal_line_id"] for line in tax["lines"]}) == len(tax["lines"])
    # Independent UAH control, including the synthetic initial 311 balance.
    return dict((await db.execute(select(Account.code, func.sum(Line.debit - Line.credit))
        .select_from(Line).join(Journal, Journal.id == Line.journal_entry_id)
        .join(Account, Account.id == Line.account_id)
        .where(Journal.company_id == cid, Account.company_id == cid, Journal.status == "posted",
               Journal.entry_date.between(period["start"], period["end"]))
        .group_by(Account.code))).all())


async def test_usd_trade_and_partial_supplier_settlements_with_distinct_costs(fx_db, fx_feed):
    db = fx_db
    c, actor, usd, local, party, _ = await seed_fx(db)
    expense = await _expense(db, c.id)
    fx_feed["USD", "2025-01-20"] = "42.7000"
    sources = dict(bank_id=usd.id, uah_bank_id=local.id)
    async with client_for(db, c, actor) as client:
        _, buy = await book(client, operation("buy", amount="110.00", actual_uah="4632.50", **sources))
        assert buy["uah"] == "4620.00" and buy["spread"] == "-12.50"
        supplier, expense_row = await book(client, operation(
            "payable", "2025-01-20", counterparty_id=party.id, account_id=expense, amount="100.00"))
        assert expense_row["uah"] == "4270.00"
        _, sale = await book(client, operation("sell", END, amount="10.00", actual_uah="432.40", **sources))
        assert sale["spread"] == "2.40" and sale["realized"] == "10.00"
        # The January 31 quote is 43.00, versus 42.70 on the debt and 42.00 in the bank.
        target = dict(bank_id=usd.id, debt_id=supplier["id"])
        _, part = await book(client, operation("settle", END, amount="33.33", **target))
        assert (part["uah"], part["cash_effect"], part["realized"]) == ("1433.19", "33.33", "23.33")
        intermediate = summary(await call(client, "report", dict(day=END)))
        assert intermediate["payable"] == intermediate["bank"] == "66.67"
        assert intermediate["payable_uah"] == "2846.81" and intermediate["bank_uah"] == "2800.14"
        _, final = await book(client, operation("settle", END, amount="66.67", **target))
        assert (final["uah"], final["cash_effect"], final["realized"]) == ("2866.81", "66.67", "46.67")
        report = await call(client, "report", dict(day=END))
        assert not report["debts"] and not report["warnings"]
        totals = summary(report)
        assert all(totals[k] == "0.00" for k in ("bank", "bank_uah", "payable", "payable_uah", "unrealized"))
        assert (totals["gain"], totals["loss"], totals["realized"]) == ("110.00", "30.00", "80.00")
        assert (totals["spread_gain"], totals["spread_loss"], totals["spread"]) == ("2.40", "12.50", "-10.10")
        await call(client, "preview", operation("settle", END, amount="0.01", **target), 409)
    gl = await _check_january(db, c.id, {"92": "4270", "714": "110", "945": "30",
                                      "711": "2.40", "942": "12.50"}, "112.40", "4312.50")
    assert gl["312"] == gl["632"] == 0
    assert gl["311"] == D("295799.90")


async def test_eur_decline_revalues_residuals_and_preserves_january_after_final_payment(fx_db, fx_feed):
    db = fx_db
    c, actor, usd, local, party, _ = await seed_fx(db)
    eur = await _eur(db, c.id)
    fx_feed["EUR", NEXT] = "41.2500"
    sources = dict(bank_id=eur, uah_bank_id=local.id)
    async with client_for(db, c, actor) as client:
        await book(client, operation("buy", code="EUR", amount="70.00", actual_uah="3080.00", **sources))
        supplier, _ = await book(client, operation("payable", code="EUR", account_id=await _expense(db, c.id),
                                                  counterparty_id=party.id, amount="80.00"))
        target = dict(bank_id=eur, debt_id=supplier["id"])
        _, part = await book(client, operation("settle", END, "EUR", amount="40.00", **target))
        assert part["realized"] == "0.00" and part["cash_effect"] == "-110.00"
        _, changed = await book(client, operation("revalue", END, "EUR"))
        assert changed["unrealized"] == "27.50" and changed["cash_effect"] == "-82.50"
        january = await call(client, "report", dict(day=END))
        assert summary(january)["bank"] == summary(january)["payable"] == "0.00"
        totals = summary(january, "EUR")
        assert (totals["bank"], totals["bank_uah"]) == ("30.00", "1237.50")
        assert (totals["payable"], totals["payable_uah"]) == ("40.00", "1650.00")
        assert (totals["gain"], totals["loss"]) == ("220.00", "192.50")
        await book(client, operation("buy", NEXT, "EUR", amount="10.00", actual_uah="412.50", **sources))
        _, last = await book(client, operation("settle", NEXT, "EUR", amount="40.00", **target))
        assert last["realized"] == last["cash_effect"] == "0.00"
        after = await call(client, "report", dict(day=NEXT))
        assert not after["debts"] and summary(after, "EUR")["bank_uah"] == "0.00"
        assert summary(await call(client, "report", dict(day=END)), "EUR") == totals
    gl = await _check_january(db, c.id, {"92": "3520", "714": "220", "945": "192.50"}, "220", "3712.50")
    assert gl["3122"] == D("1237.50") and gl["632"] == D("-1650.00")


async def test_reject_cross_currency_wrong_bank_and_overdraft_without_gl_effect(fx_db, fx_feed):
    db = fx_db
    c, actor, usd, local, party, income = await seed_fx(db)
    eur = await _eur(db, c.id)
    async with client_for(db, c, actor) as client:
        supplier, _ = await book(client, operation("payable", counterparty_id=party.id,
                                                  account_id=await _expense(db, c.id), amount="10.00"))
        await book(client, operation("buy", amount="5.00", bank_id=usd.id, uah_bank_id=local.id,
                                     actual_uah="210.00"))
        before = await call(client, "report", dict(day=END))
        for rejected in (
            operation("payable", account_id=income.id, counterparty_id=party.id, amount="1.00"),
            operation("settle", debt_id=supplier["id"], bank_id=eur, amount="1.00"),
            operation("settle", code="EUR", debt_id=supplier["id"], bank_id=eur, amount="1.00"),
            operation("settle", debt_id=supplier["id"], bank_id=usd.id, amount="5.01"),
            operation("sell", bank_id=usd.id, uah_bank_id=local.id, amount="5.01", actual_uah="210.42"),
            operation("buy", bank_id=usd.id, uah_bank_id=eur, amount="1.00", actual_uah="42.00"),
            operation("buy", bank_id=usd.id, uah_bank_id=local.id, amount="7138.00", actual_uah="299790.01"),
        ):
            await call(client, "preview", rejected, 409)
            await call(client, "post", dict(rejected, hash="a"*64), 409)
        assert await call(client, "report", dict(day=END)) == before
    assert await db.scalar(select(func.count(FxEvent.id)).where(FxEvent.company_id == c.id)) == 2
    assert await db.scalar(select(func.count(Journal.id)).where(Journal.company_id == c.id)) == 3
