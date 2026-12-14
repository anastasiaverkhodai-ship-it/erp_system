"""Cross-module bank checks, authorization and immutable posted FX evidence."""
import asyncio
from datetime import date
from decimal import Decimal as D
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.fx import FxEvent
from app.models.journal_entry import JournalEntry as Journal
from app.models.user import User
from app.services import fx, treasury
from app.api.v1.management import _access, _snapshot
from app.schemas.fx import Post
from app.services.accounting_reversal import reverse_journal_entry
from app.services.treasury_sources import read_position
from fx_fixtures import _profit_runtime, _management_runtime, _treasury_runtime, _fx_runtime, treasury_db, fx_db, fx_feed
from test_fx_postgresql import FIRST, END, READ, POST, FULL, seed_fx, operation, call, client_for, book, summary
from test_profit_tax_ledger_postgresql import post_pair
from test_profit_tax_postgresql import rights
from test_treasury_postgresql import decide, request, action_path, client_for as treasury_client
from test_treasury_sources_postgresql import _line


pytestmark = pytest.mark.asyncio


def purchase(bank, local, **overrides):
    data = dict(amount="100", bank_id=bank.id, uah_bank_id=local.id, actual_uah="4250")
    return operation("buy", **dict(data, **overrides))


async def test_preflight(fx_db):
    sql = Path(__file__).resolve().parents[1] / "scripts/check_fx_access.sql"
    assert (await fx_db.execute(text(sql.read_text()))).all() == []


@pytest.mark.parametrize("first", [True, False])
async def test_statement_before_or_after_exchange_with_reversal(fx_db, fx_feed, first):
    db = fx_db
    c, u, bank, local, party, revenue = await seed_fx(db)
    day = date.fromisoformat(FIRST)
    data = purchase(bank, local)
    async with client_for(db, c, u) as client:
        if first:
            line = await _line(db, c, local, "-4250.00", day)
            await db.commit()
            await call(client, "preview", data, 409)
            await call(client, "preview", dict(data, statement_line_id=line.id, actual_uah="4249"), 409)
            visible = (await call(client, "status"))["statement_lines"]
            assert visible == [dict(id=line.id, bank_id=local.id, day=FIRST, amount="-4250.00")]
            data["statement_line_id"] = line.id
        event, _ = await book(client, data)
        if not first:
            line = await _line(db, c, local, "-4250.00", day)
            await db.commit()
            report = await call(client, "report", dict(day=FIRST))
            assert report["events"][0]["match_ids"] == [line.id]
            claim = operation("match", event_id=event["id"], statement_line_id=line.id)
            bound, view = await book(client, claim)
            assert bound["journal_id"] is None and not view["lines"]
            await call(client, "preview", dict(claim, request_key=uuid4().hex), 409)
        position = await read_position(db, c.id, day)
        assert position["reconciliation"]["matched_count"] == 1
        assert position["reconciliation"]["lines"][0]["status"] == "fx"
        assert position["resources"][0]["balance"] == "295750.00"
        assert await db.scalar(select(func.count()).select_from(Journal).where(Journal.company_id == c.id)) == 2
        report = await call(client, "report", dict(day=FIRST))
        assert summary(report)["spread"] == "-50.00"
        assert report["events"][-1]["statement_line_id"] == line.id
        await book(client, operation("reverse", event_id=event["id"] if first else bound["id"]))
        position = await read_position(db, c.id, day)
        assert position["reconciliation"]["matched_count"] == 0
        assert position["resources"][0]["balance"] == ("300000.00" if first else "295750.00")


async def test_reject_ambiguous_statement(fx_db, fx_feed):
    c, u, bank, local, _, _ = await seed_fx(fx_db)
    for _ in range(2):
        line = await _line(fx_db, c, local, "-4250", date.fromisoformat(FIRST))
    await fx_db.commit()
    async with client_for(fx_db, c, u) as client:
        await call(client, "preview", purchase(bank, local, statement_line_id=line.id), 409)


async def test_rate_preview_retry_and_double_submit(fx_db, fx_feed):
    db = fx_db
    c, u, bank, local, party, revenue = await seed_fx(db)
    async with client_for(db, c, u) as client:
        converted = await call(client, "quote", dict(source="EUR", target="USD", amount="100", day=FIRST))
        assert converted["result"] == "104.76" and len(converted["urls"]) == 2
        data = operation("receivable", account_id=revenue.id, counterparty_id=party.id, amount="100")
        await call(client, "preview", dict(data, rate="1"), 422)
        await call(client, "preview", dict(data, day="2024-11-04"), 409)
        await call(client, "preview", dict(data, day="2025-01-21"), 409)
        calc = await call(client, "preview", data)
        req = dict(data, hash=calc["hash"])
        fx_feed["USD", FIRST] = "42.01"
        await call(client, "post", req, 409)
        fx_feed["USD", FIRST] = "42.0000"
        first, retry = await asyncio.gather(call(client, "post", req), call(client, "post", req))
        assert first == retry
        fx_feed.clear()
        assert await call(client, "post", req) == first
        await call(client, "post", dict(req, amount="101"), 409)
        await call(client, "preview", dict(data, request_key=uuid4().hex), 409)
        copy = await call(client, "quote", dict(source="USD", target="UAH", amount="100", day=FIRST))
        assert copy["result"] == "4200.00"
        assert await db.scalar(select(func.count()).select_from(FxEvent).where(FxEvent.company_id == c.id)) == 1
        assert await db.scalar(select(func.count()).select_from(Journal).where(Journal.company_id == c.id)) == 2


async def test_stale_preview_and_unregistered_ledger_amount(fx_db, fx_feed):
    db = fx_db
    c, u, bank, local, party, revenue = await seed_fx(db)
    async with client_for(db, c, u) as client:
        data = purchase(bank, local)
        calc = await call(client, "preview", data)
        await book(client, operation("receivable", amount="1.00", account_id=revenue.id, counterparty_id=party.id))
        await call(client, "post", dict(data, hash=calc["hash"]), 409)
        await post_pair(db, c.id, u.id, date.fromisoformat(FIRST), "3129", "361", "100")
        await db.commit()
        status = await call(client, "status")
        assert not status["can_post"] and not status["totals"]
        assert any("3129" in msg for msg in status["warnings"])
        await call(client, "preview", data, 409)


@pytest.mark.parametrize("permissions", [(), READ[:-1], READ, POST])
async def test_missing_rights(fx_db, fx_feed, permissions):
    c, u, bank, local, _, _ = await seed_fx(fx_db, permissions=permissions)
    async with client_for(fx_db, c, u) as client:
        await call(client, "status", None, 200 if set(permissions).issuperset(READ) else 403)
        await call(client, "preview", purchase(bank, local), 403)
        await call(client, "post", dict(purchase(bank, local), hash="a"*64), 403)


async def test_tenant_closed_month_and_immutable_link(fx_db, fx_feed):
    db = fx_db
    c, u, bank, local, party, revenue = await seed_fx(db)
    other, _, foreign, _, _, _ = await seed_fx(db)
    async with client_for(db, c, None) as client:
        await call(client, "status", None, 401)
    async with client_for(db, c, u) as client:
        await call(client, f"https://example.test/api/v1/companies/{other.id}/fx/status", None, 403)
        await call(client, "preview", purchase(foreign, local), 409)
        posted, _ = await book(client, purchase(bank, local))
        same, view = await book(client, operation("revalue"))
        assert view["lines"] == [] and same["journal_id"] is None
        await call(client, "preview", purchase(bank, local), 409)
        fx_feed["USD", "2025-03-31"] = "42.8"
        data = operation("revalue", "2025-03-31")
        check = await call(client, "preview", data)
        await call(client, "post", dict(data, hash=check["hash"]), 409)
        assert (await call(client, "status"))["events"][0]["id"] == same["id"]
    with pytest.raises(DBAPIError) as error:
        async with db.begin_nested():
            await reverse_journal_entry(db, c.id, posted["journal_id"], date.fromisoformat(FIRST), u.id)
            await db.execute(text("SET CONSTRAINTS fx_reversal IMMEDIATE"))
    assert error.value.orig.sqlstate == "23514"


async def test_treasury_approval_invalidates_earlier_fx_snapshot(fx_db, fx_feed):
    db = fx_db
    c, u, bank, local, party, _ = await seed_fx(db)
    reviewer = User(email=uuid4().hex+"@example.com", password_hash="TEST", first_name="Тест",
                    last_name="Погодження", is_active=True)
    db.add(reviewer)
    await db.flush()
    await rights(db, c, reviewer, FULL)
    await db.commit()
    async with treasury_client(db, c, u) as client:
        result = await call(client, "requests", request(local, party, "299000.00"))
    async with AsyncSession(db.bind, expire_on_commit=False) as stale:
        await _snapshot(stale)
        access = await _access(stale, c.id, u.id)
        data = purchase(bank, local)
        async with client_for(db, c, u) as client:
            digest = (await call(client, "preview", data))["hash"]
        async with treasury_client(db, c, reviewer) as client:
            await call(client, action_path(result["payment_id"]), decide("approve"))
        with pytest.raises(DBAPIError) as failure:
            await fx.post(stale, access, Post(**data, hash=digest))
        assert failure.value.orig.sqlstate == "40001"
        await stale.rollback()
    async with client_for(db, c, u) as client:
        await call(client, "preview", data, 409)
        assert not (await call(client, "status"))["events"]
    assert await db.scalar(select(func.count()).select_from(Journal).where(Journal.company_id == c.id)) == 1


async def test_backdated_exchange_cannot_create_intermediate_uah_deficit(fx_db, fx_feed):
    c, u, bank, local, _, _ = await seed_fx(fx_db)
    await post_pair(fx_db, c.id, u.id, date(2025, 1, 21), "361", "311", "299000.00")
    await post_pair(fx_db, c.id, u.id, date(2025, 1, 30), "311", "361", "299000.00")
    await fx_db.commit()
    async with client_for(fx_db, c, u) as client:
        await call(client, "preview", purchase(bank, local), 409)
        posted, _ = await book(client, dict(purchase(bank, local), day=END))
        assert posted["journal_id"]
