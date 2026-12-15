"""24.4. Verify committed ledger history across sessions on a migrated private database."""
import asyncio
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from profit_tax_fixtures import _profit_runtime, profit_db
from test_profit_tax_ledger_postgresql import _open_month, post_pair, seed_profit_company
from test_profit_tax_postgresql import api, rights
from app.services.accounting_reversal import reverse_journal_entry
from app.services.profit_tax_ledger import read_profit_ledger


pytestmark = pytest.mark.asyncio
ORIGINAL = date(2026, 3, 31)
CORRECTION = date(2026, 4, 1)


async def prepare(db):
    company, actor = await seed_profit_company(db)
    other, reader = await seed_profit_company(db)
    await rights(db, company, actor, {"journal_entries.reverse"})
    await rights(db, company, reader, {"journal_entries.read"})
    await rights(db, other, actor, {"journal_entries.reverse"})
    entry = await post_pair(db, company.id, actor.id, ORIGINAL, "361", "702", "1450.03")
    await _open_month(db, company.id, CORRECTION)
    await db.commit()
    url = f"https://example.test/api/v1/companies/{company.id}/journal-entries/{entry.id}/reverse"
    return company, actor, other, reader, entry.id, url


async def history(db, cid):
    async with AsyncSession(db.bind) as auditor:
        return (await auditor.execute(text("""
            SELECT j.id, j.status, j.entry_date, j.reversal_of_id, j.reversed_by, j.posted_at,
                   l.line_no, a.code, l.debit, l.credit
              FROM journal_entries j
              JOIN journal_entry_lines l ON l.journal_entry_id = j.id
              JOIN accounts a ON a.id = l.account_id AND a.company_id = j.company_id
             WHERE j.company_id = :cid ORDER BY j.id, l.line_no
        """), {"cid": cid})).all()


async def test_correction_cannot_precede_its_source_in_an_open_period(profit_db):
    db = profit_db
    c, actor, other, reader, _, url = await prepare(db)
    before = await history(db, c.id)
    assert len(before) == 2 and all(r.status == "posted" for r in before)
    async with api(db, c, reader) as client:
        assert (await client.post(url, json={"reversal_date": "2026-03-31"})).status_code == 403
    async with api(db, c, actor) as client:
        wrong = url.replace(f"/companies/{c.id}/", f"/companies/{other.id}/")
        assert (await client.post(wrong, json={"reversal_date": "2026-03-31"})).status_code == 404
        early = await client.post(url, json={"reversal_date": "2026-03-30"})
        assert early.status_code == 409, early.text
        assert await history(db, c.id) == before
        assert (await client.post(url, json={"reversal_date": "2026-03-31"})).status_code == 201
    assert len(await history(db, c.id)) == 4 and not await history(db, other.id)


async def test_rollback_concurrent_reversal_and_prior_period_stability(profit_db):
    db = profit_db
    c, actor, other, _, source, url = await prepare(db)
    before = await history(db, c.id)
    first = dict(company_id=c.id, start=date(2026, 1, 1), end=ORIGINAL)
    snapshot = await read_profit_ledger(db, **first)
    assert snapshot["income"] == Decimal("1450.03") and not snapshot["warnings"]
    await db.commit()
    async with AsyncSession(db.bind) as transient:
        candidate = await reverse_journal_entry(transient, c.id, source, CORRECTION, actor.id)
        assert candidate.reversal_of_id == source
        assert await history(db, c.id) == before
        await transient.rollback()
    assert await history(db, c.id) == before
    data = {"reversal_date": CORRECTION.isoformat()}
    async with api(db, c, actor) as client:
        replies = await asyncio.wait_for(asyncio.gather(
            client.post(url, json=data), client.post(url, json=data)), 15)
        assert sorted(r.status_code for r in replies) == [201, 409]
        winner = next(r.json()["id"] for r in replies if r.status_code == 201)
        assert (await client.post(url, json=data)).status_code == 409
        reverse_again = url.replace(f"/{source}/reverse", f"/{winner}/reverse")
        assert (await client.post(reverse_again, json=data)).status_code == 409
    final = await history(db, c.id)
    assert len(final) == 4 and not await history(db, other.id)
    for saved, original, undo in zip(before, final[:2], final[2:], strict=True):
        assert original.id == saved.id == source and original.reversed_by == actor.id
        assert original.status == "reversed" and original.posted_at == saved.posted_at
        assert original.entry_date == saved.entry_date == ORIGINAL and saved[6:] == original[6:]
        assert (undo.id, undo.status, undo.entry_date, undo.reversal_of_id) == (
            winner, "posted", CORRECTION, source)
        assert undo[6:] == (original.line_no, original.code, original.credit, original.debit)
    assert await read_profit_ledger(db, **first) == snapshot
    for start, amount in ((CORRECTION, "-1450.03"), (first["start"], "0.00")):
        ledger = await read_profit_ledger(db, company_id=c.id, start=start, end=date(2026, 4, 30))
        assert not ledger["warnings"] and ledger["income"] == Decimal(amount)
