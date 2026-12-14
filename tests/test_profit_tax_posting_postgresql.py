"""Current tax accounting for an open reporting month. All data is synthetic."""
import asyncio
from datetime import date
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from profit_tax_fixtures import profit_db, _profit_runtime
from test_profit_tax_ledger_postgresql import _account, post_pair
from test_profit_tax_postgresql import RIGHTS, api, calc, ok, profile, request, setup

from app.models.account import Account
from app.models.journal_entry import JournalEntry, JournalEntryStatus
from app.models.journal_entry_line import JournalEntryLine
from app.models.profit_tax import ProfitTaxPosting
from app.services.accounting_posting import AccountingPostingError

pytestmark = pytest.mark.asyncio
WRITE = (*RIGHTS, "journal_entries.create", "journal_entries.reverse")
Q1 = date(2026, 3, 31)


async def prepare(db, *, roles=WRITE, accounts=True):
    c, u = await setup(db, 6, permissions=roles)
    await post_pair(db, c.id, u.id, Q1, "361", "702", "100000.00")
    if accounts:
        for code in ("98", "641"):
            await _account(db, c.id, code)
    await db.commit()
    async with api(db, c, u) as client:
        p = await ok(client, "profiles", profile(prior_income=50000000))
        q = calc(p, period_end=Q1.isoformat())
        first = await ok(client, "drafts", await request(client, q))
    return c, u, p, first


def url(draft, action="post"):
    return f"drafts/{draft['id']}/{action}"


def body(draft, previous=None):
    return dict(expected_digest=draft["digest"], source="Тестова довідка 31.03.2026",
                request_key=uuid4().hex, confirmed=True,
                prior_posting_id=previous["id"] if previous else None)


async def correct(client, p, first, amount):
    fact = calc(p, period_end=Q1.isoformat(), adjustments=[dict(
        kind="loss", source="Звіт за 2025", line="3.2.4", amount=amount)])
    return await ok(client, "drafts", await request(client, fact, replaces_id=first["id"],
                                                   reason="Уточнення суми збитку"))


async def lines(db, cid, jid):
    return (await db.execute(select(Account.code, JournalEntryLine.debit, JournalEntryLine.credit)
        .join(JournalEntryLine, JournalEntryLine.account_id == Account.id)
        .where(Account.company_id == cid, JournalEntryLine.journal_entry_id == jid)
        .order_by(JournalEntryLine.line_no))).all()


async def test_concurrent_retry_posting_and_partial_correction_with_zero(profit_db):
    db = profit_db
    c, u, p, a = await prepare(db)
    async with api(db, c, u) as client:
        assert (await client.get(url(a, "reconciliation"))).json()["can_post"]
        operation = body(a)
        one, retry = await asyncio.gather(ok(client, url(a), operation), ok(client, url(a), operation))
        assert one == retry and one["reversal_id"] is None
        assert await lines(db, c.id, one["journal_id"]) == [("98", 18000, 0), ("641", 0, 18000)]
        assert (await client.get(url(a, "reconciliation"))).json()["status"] == "matched"
        assert (await client.post(url(a), json=body(a))).status_code == 409
        assert (await client.post(url(a), json=dict(operation, source="Інша довідка"))).status_code == 409
        b = await correct(client, p, a, 1000)
        assert (await client.post(url(b), json=body(b))).status_code == 409
        two = await ok(client, url(b), body(b, one))
        assert await lines(db, c.id, two["reversal_id"]) == [("98", 0, 18000), ("641", 18000, 0)]
        assert await lines(db, c.id, two["journal_id"]) == [("98", 17820, 0), ("641", 0, 17820)]
        assert await db.scalar(select(JournalEntry.status).where(
            JournalEntry.id == one["journal_id"])) == JournalEntryStatus.REVERSED
        third = await correct(client, p, b, 100000)
        zero = await ok(client, url(third), body(third, two))
        assert zero["journal_id"] is None and zero["amount"] == "0"
        assert (await client.get(url(third, "reconciliation"))).json()["recorded"] == "0.00"
        assert len((await db.scalars(select(ProfitTaxPosting.id).where(
            ProfitTaxPosting.company_id == c.id))).all()) == 3
        assert (await client.get(f"drafts/{a['id']}")).json() == a
        for sql in ("UPDATE profit_tax_postings SET source='bad'", "DELETE FROM profit_tax_postings",
                    "TRUNCATE profit_tax_postings"):
            with pytest.raises(DBAPIError):
                async with db.begin_nested():
                    await db.execute(text(sql))


async def test_signed_cumulative_change_and_prior_period_guard(profit_db):
    db = profit_db
    c, u, p, a = await prepare(db)
    async with api(db, c, u) as client:
        await post_pair(db, c.id, u.id, date(2026, 4, 15), "92", "631", "50000.00")
        await db.commit()
        half = await ok(client, "drafts", await request(client,
            calc(p, period_end="2026-06-30", previous_draft_id=a["id"])))
        assert (await client.post(url(half), json=body(half))).status_code == 409
        one = await ok(client, url(a), body(a))
        two = await ok(client, url(half), body(half))
        assert two["amount"] == "-9000"
        assert await lines(db, c.id, two["journal_id"]) == [("641", 9000, 0), ("98", 0, 9000)]
        assert (await client.get(url(half, "reconciliation"))).json()["recorded"] == "9000.00"
        update = await correct(client, p, a, 500)
        assert (await client.post(url(update), json=body(update, one))).status_code == 409


@pytest.mark.parametrize("reason", ["missing", "no_create", "closed", "stale", "partial", "tampered", "refused"])
async def test_blocked_posts_do_not_write(profit_db, reason):
    db = profit_db
    c, u, p, a = await prepare(db, accounts=reason != "missing", roles=RIGHTS if reason == "no_create" else WRITE)
    data = body(a)
    if reason == "closed":
        await db.execute(text("UPDATE accounting_periods SET status='closed',is_locked=true "
                              "WHERE company_id=:c AND month=3"), {"c": c.id})
    if reason == "stale":
        await post_pair(db, c.id, u.id, Q1, "92", "631", "1000.00")
    if reason == "partial":
        await post_pair(db, c.id, u.id, Q1, "98", "641", "100.00")
    if reason == "tampered":
        data["expected_digest"] = "0"*64
    if reason == "refused":
        data["confirmed"] = False
    await db.commit()
    async with api(db, c, u) as client:
        r = await client.post(url(a), json=data)
        assert r.status_code == (403 if reason == "no_create" else 409), r.text[:200]
        assert not await db.scalar(select(ProfitTaxPosting.id).where(ProfitTaxPosting.company_id == c.id))


@pytest.mark.parametrize("case", ["missing_right", "failed_replacement"])
async def test_correction_is_atomic_and_requires_reverse(profit_db, case):
    db = profit_db
    c, u, p, a = await prepare(db, roles=WRITE[:-1] if case == "missing_right" else WRITE)
    async with api(db, c, u) as client:
        first = await ok(client, url(a), body(a))
        b = await correct(client, p, a, 1000)
        with patch("app.services.profit_tax_posting.post_journal_entry",
                   side_effect=AccountingPostingError("synthetic rollback")) as post:
            r = await client.post(url(b), json=body(b, first))
            assert r.status_code == (403 if case == "missing_right" else 409)
            assert post.await_count == (0 if case == "missing_right" else 1)
        assert await db.scalar(select(JournalEntry.status).where(
            JournalEntry.id == first["journal_id"])) == JournalEntryStatus.POSTED
        assert not await db.scalar(select(JournalEntry.id).where(JournalEntry.reversal_of_id == first["journal_id"]))
        assert not await db.scalar(select(ProfitTaxPosting.id).where(ProfitTaxPosting.draft_id == b["id"]))
        assert Decimal((await client.get(url(b, "reconciliation"))).json()["recorded"]) == 18000


async def test_manual_accrual_in_june_cannot_replace_march_for_row_18(profit_db):
    db = profit_db
    c, u, p, a = await prepare(db)
    await post_pair(db, c.id, u.id, date(2026, 6, 30), "98", "641", "18000.00")
    await post_pair(db, c.id, u.id, date(2026, 5, 15), "361", "702", "1000.00")
    await db.commit()
    async with api(db, c, u) as client:
        half = await ok(client, "drafts", await request(client,
            calc(p, period_end="2026-06-30", previous_draft_id=a["id"])))
        state = (await client.get(url(half, "reconciliation"))).json()
        assert not state["can_post"] and "18" in state["posting_note"]
        assert (await client.post(url(half), json=body(half))).status_code == 409


async def test_cannot_reverse_linked_journal_outside_correction(profit_db):
    from app.services.accounting_reversal import reverse_journal_entry
    db = profit_db
    c, u, p, a = await prepare(db)
    async with api(db, c, u) as client:
        one = await ok(client, url(a), body(a))
    cid, uid = c.id, u.id
    with pytest.raises(DBAPIError) as err:
        await reverse_journal_entry(db, cid, one["journal_id"], Q1, uid)
        await db.commit()
    assert err.value.orig.sqlstate == "23514"
    await db.rollback()
    assert await db.scalar(select(JournalEntry.status).where(
        JournalEntry.id == one["journal_id"])) == JournalEntryStatus.POSTED
    assert not await db.scalar(select(JournalEntry.id).where(JournalEntry.reversal_of_id == one["journal_id"]))
