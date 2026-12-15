"""Plan vs posted FX through authenticated APIs in an isolated migrated PostgreSQL."""
from datetime import date
from decimal import Decimal as D
from pathlib import Path

import pytest
from sqlalchemy import select, text

from app.models.account import Account
from app.models.fx import FxEvent
from app.models.journal_entry import JournalEntry as Journal
from app.models.journal_entry_line import JournalEntryLine as Line
from fx_fixtures import fx_feed
from reports_fixtures import (_profit_runtime, _management_runtime, _treasury_runtime, _fx_runtime,
                              _reports_runtime, reports_db)
from test_budget_postgresql import command
from test_fx_payable_postgresql import _expense, _eur
from test_fx_postgresql import (FULL as FX_PERMISSIONS, END, NEXT, book, call, client_for,
                                operation, seed_fx, summary)
from test_reports_postgresql import FULL, query, read


pytestmark = pytest.mark.asyncio
PLANS = "https://example.test/api/v1/companies/{}/budget/plans"


async def _plan(client, cid):
    path = PLANS.format(cid)
    data = command(year=2025, opening_cash="0.00")
    for row in data["months"]:
        row.update(cash_in="0.00", cash_out="0.00")
    data["months"][0].update(cash_in="300000.00", cash_out="1700.00")
    plan = await call(client, path, data)
    assert await call(client, path, data) == plan
    await call(client, path, dict(data, year=2026), 409)
    return path + f"/{plan['id']}/analysis"


async def _actuals(client, path, month, incoming, outgoing, opex):
    result = await call(client, path, dict(through=month))
    assert not result["warnings"] and not result["unavailable_months"]
    totals = result["totals"]
    assert totals["cash_in"]["actual"] == incoming
    assert totals["cash_out"]["actual"] == outgoing
    assert totals["opex"]["actual"] == opex
    assert D(totals["net_flow"]["actual"]) == D(incoming) - D(outgoing)
    assert result["forecast_closing_cash"] == totals["net_flow"]["actual"]
    return result


async def _cash_source(db, cid, result, event, metric, code, amount):
    rows = [s for s in result["sources"] if s["metric"] == metric
            and s["journal_entry_id"] == event["journal_id"]]
    row, = rows
    assert row["account_codes"] == [code] and row["amount"] == amount
    line_id, = row["journal_line_ids"]
    query = (select(Line.debit - Line.credit, Journal.reversal_of_id)
             .join(Journal, Journal.id == Line.journal_entry_id)
             .join(Account, Account.id == Line.account_id)
             .join(FxEvent, FxEvent.journal_id == Journal.id)
             .where(Journal.company_id == cid, Journal.id == event["journal_id"], Line.id == line_id,
                    FxEvent.id == event["id"], FxEvent.company_id == cid, Account.code == code))
    value, reversal = (await db.execute(query)).one()
    assert reversal == row["reversal_of_id"]
    assert value == (D(amount) if metric == "cash_in" else -D(amount))


async def test_partial_supplier_payment_only_external_cash_and_february_reversal(reports_db, fx_feed):
    db = reports_db
    c, actor, usd, local, party, _ = await seed_fx(db, permissions=FULL.union(FX_PERMISSIONS))
    expense = await _expense(db, c.id)
    async with client_for(db, c, actor) as client:
        path = await _plan(client, c.id)
        await book(client, operation("buy", amount="100.00", bank_id=usd.id,
                                     uah_bank_id=local.id, actual_uah="4212.50"))
        debt, _ = await book(client, operation("payable", amount="100.00",
                                              counterparty_id=party.id, account_id=expense))
        request = operation("settle", END, amount="40.00", bank_id=usd.id, debt_id=debt["id"])
        paid, preview = await book(client, request)
        assert (preview["uah"], preview["cash_effect"]) == ("1720.00", "40.00")
        assert await call(client, "post", dict(request, hash=preview["hash"])) == paid
        await call(client, "post", dict(request, hash=preview["hash"], amount="41.00"), 409)
        jan = await _actuals(client, path, 1, "300000.00", "1720.00", "4252.50")
        assert jan["totals"]["cash_out"]["variance"] == "20.00"
        await _cash_source(db, c.id, jan, paid, "cash_out", "312", "1720.00")
        undo, _ = await book(client, operation("reverse", NEXT, event_id=paid["id"]))
        feb = await _actuals(client, path, 2, "300000.00", "0.00", "4212.50")
        assert feb["months"][1]["metrics"]["cash_out"]["actual"] == "-1720.00"
        await _cash_source(db, c.id, feb, undo, "cash_out", "312", "-1720.00")
        assert await call(client, path, dict(through=1)) == jan
        assert summary(await call(client, "report", dict(day=NEXT)))["payable"] == "100.00"
        for when, flow, effect, closing in ((END, "-1720.00", "40.00", "298307.50"),
                                            (NEXT, "1720.00", "-40.00", "299987.50")):
            day = date.fromisoformat(when)
            line, = (await read(client, c, query("cash", day, day)))["rows"]
            values = line["values"]
            assert D(values["incoming"]) - D(values["outgoing"]) == D(flow)
            assert (values["transfer"], values["closing"]) == (effect, closing)


async def test_declining_eur_remeasurement_does_not_inflate_outgoings(reports_db, fx_feed):
    db = reports_db
    c, actor, usd, local, party, _ = await seed_fx(db, permissions=FULL.union(FX_PERMISSIONS))
    eur = await _eur(db, c.id)
    expense = await _expense(db, c.id)
    async with client_for(db, c, actor) as client:
        path = await _plan(client, c.id)
        await book(client, operation("buy", code="EUR", amount="70.00", bank_id=eur,
                                     uah_bank_id=local.id, actual_uah="3080.00"))
        debt, _ = await book(client, operation("payable", code="EUR", amount="80.00",
                                              counterparty_id=party.id, account_id=expense))
        before = await _actuals(client, path, 1, "300000.00", "0.00", "3520.00")
        for bank, amount in ((usd.id, "40.00"), (eur, "70.01")):
            await call(client, "preview", operation("settle", END, "EUR", amount=amount,
                                                     bank_id=bank, debt_id=debt["id"]), 409)
        assert await call(client, path, dict(through=1)) == before
        paid, preview = await book(client, operation("settle", END, "EUR", amount="40.00",
                                                    bank_id=eur, debt_id=debt["id"]))
        assert (preview["uah"], preview["cash_effect"]) == ("1650.00", "-110.00")
        _, revaluation = await book(client, operation("revalue", END, "EUR"))
        assert revaluation["cash_effect"] == "-82.50"
        result = await _actuals(client, path, 1, "300000.00", "1650.00", "3712.50")
        await _cash_source(db, c.id, result, paid, "cash_out", "3122", "1650.00")
        day = date.fromisoformat(END)
        report = await read(client, c, query("cash", day, day))
        assert [x["values"]["transfer"] for x in report["rows"]] == ["-110.00", "-82.50"]
        assert report["rows"][-1]["values"]["closing"] == "298157.50"
        assert report["rows"][-1]["values"]["source"].startswith("Переоцінка валюти")
        assert not any("потребує розподілу" in warning for warning in report["warnings"])


async def test_currency_receipt_reversal_preserves_sales_and_isolates_tenants(reports_db, fx_feed):
    db = reports_db
    c, actor, usd, _, party, revenue = await seed_fx(db, permissions=FULL.union(FX_PERMISSIONS))
    other, owner, *_ = await seed_fx(db, permissions=FULL.union(FX_PERMISSIONS))
    async with client_for(db, other, owner) as client:
        other_path = await _plan(client, other.id)
    async with client_for(db, c, actor) as client:
        path = await _plan(client, c.id)
        await call(client, other_path, dict(through=1), 403)
        invoice, _ = await book(client, operation("receivable", account_id=revenue.id,
                                                  counterparty_id=party.id, amount="100.00"))
        received, _ = await book(client, operation("settle", END, amount="35.01",
                                                  debt_id=invoice["id"], bank_id=usd.id))
        result = await _actuals(client, path, 1, "301505.43", "0.00", "0.00")
        assert result["totals"]["sales"]["actual"] == "4200.00"
        await _cash_source(db, c.id, result, received, "cash_in", "312", "1505.43")
        undo, _ = await book(client, operation("reverse", NEXT, event_id=received["id"]))
        feb = await _actuals(client, path, 2, "300000.00", "0.00", "0.00")
        assert feb["totals"]["sales"]["actual"] == "4200.00"
        await _cash_source(db, c.id, feb, undo, "cash_in", "312", "-1505.43")
        assert await call(client, path, dict(through=1)) == result


async def test_buy_sell_and_revalue_are_internal_movements_only(reports_db, fx_feed):
    db = reports_db
    c, actor, usd, local, *_ = await seed_fx(db, permissions=FULL.union(FX_PERMISSIONS))
    banks = dict(bank_id=usd.id, uah_bank_id=local.id)
    preflight = (Path(__file__).resolve().parents[1] / "scripts/check_budget_access.sql").read_text()
    assert not (await db.execute(text(preflight))).all()
    async with client_for(db, c, actor) as client:
        path = await _plan(client, c.id)
        _, buy = await book(client, operation("buy", amount="100.00", actual_uah="4202.50", **banks))
        _, sale = await book(client, operation("sell", END, amount="90.00", actual_uah="3871.00", **banks))
        valuation, diff = await book(client, operation("revalue", END))
        assert (buy["spread"], sale["spread"], sale["cash_effect"], diff["cash_effect"]) == (
            "-2.50", "1.00", "90.00", "10.00")
        result = await _actuals(client, path, 1, "300000.00", "0.00", "2.50")
        assert [s["account_codes"] for s in result["sources"]] == [["311"], ["942"]]
        await book(client, operation("reverse", NEXT, event_id=valuation["id"]))
        feb = await _actuals(client, path, 2, "300000.00", "0.00", "2.50")
        assert feb["sources"] == result["sources"]
    assert not (await db.execute(text(preflight))).all()
    assert not await db.scalar(text(
        "SELECT has_table_privilege('fx_events', 'UPDATE,DELETE,TRUNCATE') "
        "OR has_table_privilege('budget_plans', 'UPDATE,DELETE,TRUNCATE')"))
