"""Block 23.3/5/6. Acquisition, postings, access, idempotency and GL reconciliation."""
import asyncio
from calendar import monthrange
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import event, func, select

from profit_tax_fixtures import _profit_runtime, profit_db
from test_profit_tax_depreciation_postgresql import _charge, _commission, _fixture, _preview
from test_profit_tax_ledger_postgresql import _open_month, seed_profit_company
from test_profit_tax_postgresql import api, rights
from app.models.journal_entry import JournalEntry
from app.services.fixed_asset_depreciation_service import _posted_active_total
from app.services.fixed_asset_report_service import (
    get_fixed_asset_depreciation_report, get_fixed_asset_gl_reconciliation, get_fixed_asset_movement,
)

pytestmark = pytest.mark.asyncio


async def test_asset_post_retry_reverse_reissue_and_match_gl(profit_db):
    db = profit_db
    company, actor = await seed_profit_company(db)
    other, reader = await seed_profit_company(db)
    await rights(db, company, actor, {"journal_entries.post", "journal_entries.reverse", "journal_entries.read"})
    await rights(db, company, reader, {"journal_entries.read"})
    asset, _, _ = await _fixture(db, tenant=(company, actor))
    await _commission(db, asset, actor)
    feb = await _charge(db, asset, actor, date(2026, 2, 28))
    await _open_month(db, company.id, date(2026, 3, 31))
    await db.commit()
    base = f"https://example.test/api/v1/companies/{company.id}/fixed-assets/{asset.id}/depreciations"
    data = dict(request_key="p23-march", fixed_asset_id=asset.id, period_start="2026-03-01",
                period_end="2026-03-31", posting_date="2026-03-31")
    reversal = {"reversal_date": "2026-03-31"}
    async with api(db, company, reader) as client:
        assert (await client.post(base, json=data)).status_code == 403
        assert (await client.post(f"{base}/{feb.id}/reverse", json=reversal)).status_code == 403
    async with api(db, company, actor) as client:
        foreign = base.replace(f"/companies/{company.id}/", f"/companies/{other.id}/")
        assert (await client.post(foreign, json=data)).status_code == 403
        responses = await asyncio.gather(client.post(base, json=data), client.post(base, json=data))
        for response in responses:
            assert response.status_code == 201, response.text
        assert responses[0].json() == responses[1].json()
        original = responses[0].json()["id"]
        assert (await _preview(db, asset))["difference"] == "2666.66"
        await db.commit()  # Release the tax preview’s shared lock before a new API transaction.
        corrected = dict(data, request_key="p23-reissued")
        assert (await client.post(base, json=corrected)).status_code == 409
        assert (await client.post(f"{base}/{feb.id}/reverse", json=reversal)).status_code == 409
        url = f"{base}/{original}/reverse"
        undo = await client.post(url, json=reversal)
        assert undo.status_code == 200 and undo.json()["reversal_of_id"] == original, undo.text
        assert (await client.post(url, json=reversal)).json() == undo.json()
        assert await _posted_active_total(db, company.id, asset.id) == Decimal("3333.33")
        new = await client.post(base, json=corrected)
        assert new.status_code == 201 and new.json()["id"] != original, new.text

    scope = dict(company_id=company.id, date_from=date(2026, 1, 1), date_to=date(2026, 3, 31))
    movement = await get_fixed_asset_movement(db, **scope)
    assert movement.reconciled and not movement.issues, movement.issues
    totals = movement.totals
    assert (totals.closing_cost, totals.closing_accumulated, totals.closing_net) == (
        Decimal("120000.00"), Decimal("6666.66"), Decimal("113333.34"))
    assert (await get_fixed_asset_gl_reconciliation(db, **scope)).matched
    report = await get_fixed_asset_depreciation_report(db, **scope)
    assert report.reconciled and (report.charged, report.reversed, report.net) == (
        Decimal("9999.99"), Decimal("3333.33"), Decimal("6666.66"))
    assert report.net == await _posted_active_total(db, company.id, asset.id)
    # The automatic tax preview only supports an unambiguous original schedule.
    with pytest.raises(ValueError, match="суперечлива історія"):
        await _preview(db, asset)
    assert await db.scalar(select(func.count(JournalEntry.id)).where(JournalEntry.company_id == company.id)) == 6


async def test_asset_accumulation_round_trips_do_not_grow_with_months(profit_db):
    db = profit_db
    asset, actor, _ = await _fixture(db)
    await _commission(db, asset, actor)
    engine = db.bind.sync_engine
    counts = []
    for month in range(1, 8):
        if month > 1:
            await _charge(db, asset, actor, date(2026, month, monthrange(2026, month)[1]))
        if month not in (1, 2, 7):
            continue
        queries = []

        def observe(conn, cursor, statement, params, context, many):
            if statement.lstrip().upper().startswith("SELECT"):
                queries.append(statement)

        event.listen(engine, "before_cursor_execute", observe)
        try:
            amount = await _posted_active_total(db, asset.company_id, asset.id)
        finally:
            event.remove(engine, "before_cursor_execute", observe)
        assert amount == Decimal("3333.33") * (month - 1)
        counts.append(len(queries))
    assert counts == [1, 1, 1]
