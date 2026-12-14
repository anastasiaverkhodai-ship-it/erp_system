"""Monetary positions, currency effects and booked UAH records, under real RBAC and JWT."""
import asyncio
from contextlib import asynccontextmanager
from datetime import date
from decimal import Decimal as D
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError

from app.core.security import hash_password
from app.models.account import Account
from app.models.bank_account import BankAccount
from app.models.company import Company
from app.models.counterparty import Counterparty
from app.models.fx import FxEvent
from app.models.journal_entry import JournalEntry as Journal
from app.models.journal_entry_line import JournalEntryLine as Line
from app.models.user import User
from app.services.accounting_reversal import reverse_journal_entry
from fx_fixtures import _profit_runtime, _management_runtime, _treasury_runtime, _fx_runtime, treasury_db, fx_db, fx_feed
from test_profit_tax_ledger_postgresql import _open_month, post_pair
from test_profit_tax_postgresql import api, rights


pytestmark = pytest.mark.asyncio
READ = ("journal_entries.read", "reports.read", "counterparties.read", "payments.read",
        "bank_accounts.read", "cash_desks.read")
POST = (*READ, "journal_entries.create", "journal_entries.approve")
FULL = (*POST, "payments.manage", "journal_entries.reverse")
FIRST, END, NEXT = "2025-01-15", "2025-01-31", "2025-02-01"


async def seed_fx(db, browser=False, permissions=FULL):
    company = Company(name="Тестове підприємство")
    author = User(email="fx.author@example.com" if browser else uuid4().hex + "@example.com",
                  password_hash=hash_password("test-only-fx") if browser else "SYNTHETIC",
                  first_name="Тест", last_name="Бухгалтер", is_active=True)
    db.add_all((company, author))
    await db.flush()
    await rights(db, company, author, permissions)
    chart = {}
    for kind, codes in (("expense", ("92", "942", "945")), ("income", ("703", "711", "714")),
                        ("asset", ("311", "312", "3122", "362", "281")), ("liability", ("632",))):
        for code in codes:
            chart[code] = Account(company_id=company.id, code=code, name="Рахунок " + code,
                 account_type=kind, normal_balance="credit" if kind in ("income", "liability") else "debit")
            db.add(chart[code])
    await db.flush()

    def bank(code, gl):
        return BankAccount(company_id=company.id, accounting_account_id=chart[gl].id, name="Поточний " + code,
                           account_number="TEST-" + uuid4().hex, currency_code=code)

    usd, uah = bank("USD", "312"), bank("UAH", "311")
    party = Counterparty(company_id=company.id, name="Тестовий партнер")
    db.add_all((usd, uah, party, bank("EUR", "3122")))
    await db.flush()
    await post_pair(db, company.id, author.id, date(2025, 1, 1), "311", "361", "300000.00")
    await _open_month(db, company.id, date.fromisoformat(NEXT))
    await db.commit()
    return company, author, usd, uah, party, chart["703"]


@asynccontextmanager
async def client_for(db, company, user):
    async with api(db, company, user) as client:
        client.base_url = f"https://example.test/api/v1/companies/{company.id}/fx/"
        yield client


async def call(client, path, data=None, status=200):
    response = await (client.get(path) if data is None else client.post(path, json=data))
    assert response.status_code == status, (path, response.status_code, response.text[:380])
    if status == 200:
        assert response.headers["cache-control"] == "no-store"
    return response.json()


def operation(kind, day=FIRST, code="USD", **fields):
    return dict(kind=kind, day=day, code=code, request_key=uuid4().hex,
                reference="Документ " + uuid4().hex[:12], **fields)


async def book(client, data):
    preview = await call(client, "preview", data)
    assert sum(D(x["debit"]) - D(x["credit"]) for x in preview["lines"]) == 0
    payload = dict(data, hash=preview["hash"])
    result = await call(client, "post", payload)
    return result, preview


def summary(view, code="USD"):
    return next(x for x in view["totals"] if x["code"] == code)


async def test_sale_and_payment_revalue_and_reverse(fx_db, fx_feed):
    db = fx_db
    c, u, bank, local, party, revenue = await seed_fx(db)
    async with client_for(db, c, u) as client:
        data = operation("receivable", account_id=revenue.id, counterparty_id=party.id, amount="100.00")
        result, calc = await book(client, data)
        assert calc["uah"] == "4200.00"
        assert [x["account"] for x in calc["lines"]] == ["362", "703"]
        pay = operation("settle", END, amount="35.01", debt_id=result["id"], bank_id=bank.id)
        paid, p = await book(client, pay)
        assert p["realized"] == "35.01" and p["uah"] == "1505.43"
        rv, diff = await book(client, operation("revalue", END))
        assert diff["unrealized"] == "64.99"
        report = await call(client, "report", dict(day=END))
        assert summary(report)["gain"] == "100.00"
        assert summary(report)["cash_effect"] == "0.00"
        assert summary(report)["bank"] == "35.01"
        assert summary(report)["receivable_uah"] == "2794.57"
        await call(client, "preview", operation("reverse", NEXT, event_id=paid["id"]), 409)
        undo, preview = await book(client, operation("reverse", NEXT, event_id=rv["id"]))
        assert preview["unrealized"] == "-64.99"
        assert (await db.get(Journal, undo["journal_id"])).reversal_of_id == rv["journal_id"]
        assert (await db.get(Journal, rv["journal_id"])).status == "reversed"
        assert summary(await call(client, "report", dict(day=END))) == summary(report)
        current = await call(client, "report", dict(day=NEXT))
        assert summary(current)["receivable_uah"] == "2729.58"
        assert summary(current)["gain"] == "35.01"
        assert summary(await call(client, "status"))["gain"] == "0.00"
