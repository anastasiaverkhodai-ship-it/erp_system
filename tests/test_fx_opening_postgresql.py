"""Reconstruct monetary units from a real posted opening without duplicating its UAH entries."""
from datetime import date
from decimal import Decimal as D
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from app.models.account import Account
from app.models.fx import FxEvent
from app.models.journal_entry import JournalEntry as Journal
from app.models.journal_entry_line import JournalEntryLine as Line
from app.schemas.opening_balance import OpeningBalanceCreate
from app.services.opening_balance_service import create_opening_balance, post_opening_balance
from fx_fixtures import _profit_runtime, _management_runtime, _treasury_runtime, _fx_runtime, treasury_db, fx_db, fx_feed
from test_fx_postgresql import FIRST, END, book, call, client_for, operation, seed_fx, summary


pytestmark = pytest.mark.asyncio


async def _opening(db, company, user, *, post=True):
    ids = dict((await db.execute(select(Account.code, Account.id).where(Account.company_id == company.id))).all())
    data = OpeningBalanceCreate(request_key=uuid4().hex, opening_date=date.fromisoformat(FIRST), lines=[
        dict(account_id=ids["312"], debit="4200.00", description="Банк USD"),
        dict(account_id=ids["362"], debit="4200.00", description="Рахунок покупцеві"),
        dict(account_id=ids["632"], credit="8400.00", description="Борг постачальнику"),
    ])
    opening = await create_opening_balance(db, company.id, user.id, data)
    if post:
        journal = await post_opening_balance(db, company.id, opening.id)
        assert journal.status == "posted" and journal.id == opening.journal_entry_id
    await db.commit()
    return opening


async def _ledger(db, cid):
    stmt = (select(Journal.id, Journal.status, Line.id, Account.code, Line.debit, Line.credit)
            .select_from(Journal).join(Line, Line.journal_entry_id == Journal.id)
            .join(Account, Account.id == Line.account_id)
            .where(Journal.company_id == cid).order_by(Journal.id, Line.line_no))
    return (await db.execute(stmt)).all()


async def test_existing_bank_and_two_debts_reconcile_once_then_revalue(fx_db, fx_feed):
    db = fx_db
    c, user, usd, _, party, _ = await seed_fx(db)
    opening = await _opening(db, c, user)
    jid = opening.journal_entry_id
    before = await _ledger(db, c.id)
    lines = {row[3]: row[2] for row in before if row[0] == jid}
    async with client_for(db, c, user) as client:
        pending = await call(client, "status")
        assert pending["can_open"] and not pending["totals"]
        by_account = {x["account"]: x for x in pending["openings"]}
        assert set(by_account) == {"312", "362", "632"}
        assert by_account["312"]["code"] == "USD" and by_account["312"]["bank_id"] == usd.id
        assert {k: v["line_id"] for k, v in by_account.items()} == lines
        for code, kind, amount in (("312", "bank", 100), ("362", "receivable", 100), ("632", "payable", 200)):
            row = by_account[code]
            assert row["journal_id"] == jid and row["day"] == FIRST and row["kind"] == kind
            assert D(row["uah"]) == 42 * amount
            fields = {} if kind == "bank" else {"counterparty_id": party.id}
            data = operation("opening", row["day"], opening_line_id=row["line_id"],
                             amount=f"{amount}.00", **fields)
            result, calc = await book(client, data)
            assert result["journal_id"] is None and not calc["lines"]
            assert await call(client, "post", dict(data, hash=calc["hash"])) == result
            event = await db.get(FxEvent, result["id"])
            assert event.journal_id is None and event.payload["opening_journal_id"] == jid
            assert event.opening_line_id == lines[code]
        assert await _ledger(db, c.id) == before
        assert await db.scalar(select(func.count(FxEvent.id)).where(FxEvent.company_id == c.id)) == 3
        imported = await call(client, "report", dict(day=FIRST))
        assert not imported["openings"] and not imported["can_open"]
        assert {x["opening_line_id"] for x in imported["events"]} == set(lines.values())
        assert all(x["opening_journal_id"] == jid and x["journal_id"] is None for x in imported["events"])
        opened = summary(imported)
        assert (opened["bank"], opened["receivable"], opened["payable"]) == ("100.00", "100.00", "200.00")
        assert opened["realized"] == opened["unrealized"] == "0.00"
        booked, calc = await book(client, operation("revalue", END))
        assert booked["journal_id"] and booked["journal_id"] != jid
        assert calc["unrealized"] == "0.00" and calc["cash_effect"] == "100.00"
        result = summary(await call(client, "report", dict(day=END)))
        assert result["gain"] == result["loss"] == "200.00"
        assert result["bank_uah"] == result["receivable_uah"] == "4300.00"
        assert result["payable_uah"] == "8600.00"
        assert summary(await call(client, "report", dict(day=FIRST))) == opened
    after = await _ledger(db, c.id)
    assert [row for row in after if row[0] != booked["journal_id"]] == before
    booked_rows = [row for row in after if row[0] == booked["journal_id"]]
    assert len(booked_rows) == 6 and all(row[1] == "posted" for row in booked_rows)
    assert sum(row[4] for row in booked_rows) == sum(row[5] for row in booked_rows) == D("400.00")


async def test_refuse_draft_mismatches_foreign_lines_and_double_opening(fx_db, fx_feed):
    db = fx_db
    c, user, _, _, party, _ = await seed_fx(db)
    other, other_user, _, _, _, _ = await seed_fx(db)
    foreign = await _opening(db, other, other_user)
    foreign_line = await db.scalar(select(Line.id).where(
        Line.journal_entry_id == foreign.journal_entry_id, Line.line_no == 1))
    opening = await _opening(db, c, user, post=False)
    first_line = await db.scalar(select(Line.id).where(
        Line.journal_entry_id == opening.journal_entry_id, Line.line_no == 1))
    data = operation("opening", opening_line_id=first_line, amount="100.00")
    async with client_for(db, c, user) as client:
        assert not (await call(client, "status"))["openings"]
        await call(client, "preview", data, 409)
        await post_opening_balance(db, c.id, opening.id)
        await db.commit()
        before = await _ledger(db, c.id)
        receivable = await db.scalar(select(Line.id).where(
            Line.journal_entry_id == opening.journal_entry_id, Line.line_no == 2))
        for patch in ({"amount": "99.99"}, {"code": "EUR"}, {"day": END}, {"opening_line_id": foreign_line},
                      {"counterparty_id": party.id}, {"opening_line_id": receivable}):
            await call(client, "preview", {**data, **patch}, 409)
        assert not await db.scalar(select(FxEvent.id).where(FxEvent.company_id == c.id))
        await book(client, data)
        await call(client, "preview", dict(data, request_key=uuid4().hex), 409)
        assert await db.scalar(select(func.count(FxEvent.id)).where(FxEvent.company_id == c.id)) == 1
        assert not (await call(client, "status"))["totals"]
        assert await _ledger(db, c.id) == before
