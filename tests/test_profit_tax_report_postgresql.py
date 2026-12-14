"""Authenticated report reads from immutable drafts in isolated PostgreSQL."""
from datetime import date

import pytest

from profit_tax_fixtures import _profit_runtime, profit_db
from test_profit_tax_depreciation_postgresql import _fixture, _commission, _charge
from test_profit_tax_ledger_postgresql import post_pair
from test_profit_tax_postgresql import READ, api, calc, ok, profile, request, rights, setup

from app.models.company import Company
from app.services.profit_tax_service import fingerprint

pytestmark = pytest.mark.asyncio


async def _report(client, draft):
    response = await client.get(f"drafts/{draft['id']}/report")
    assert response.status_code == 200, response.text[:360]
    assert response.headers["X-ERP-Filing-Status"] == "BLOCKED"
    assert response.headers["Cache-Control"] == "no-store"
    output = response.json()
    assert output["kind"] == "internal" and output["official_generation"] == "BLOCKED"
    assert output["digest"] == draft["digest"]
    assert output["report_digest"] == fingerprint({k: v for k, v in output.items() if k != "report_digest"})
    return output


async def test_first_report_change_of_difference_then_corrected_amount(profit_db):
    db = profit_db
    c, u = await setup(db)
    await post_pair(db, c.id, u.id, date(2026, 1, 15), "361", "702", "100000.00")
    await db.commit()
    async with api(db, c, u) as client:
        p = await ok(client, "profiles", profile())

        async def save(kind, amount, previous=None):
            data = calc(p, adjustments=[dict(kind=kind, amount=amount, source="Акт резерву", line="Стаття 1")])
            changes = {} if previous is None else dict(
                replaces_id=previous["id"], reason="Уточнення підстави або суми резерву")
            return await ok(client, "drafts", await request(client, data, **changes))

        first = await save("provision_use", 1000)
        first_report = await _report(client, first)
        assert first_report == await _report(client, first)
        assert first_report["previous"] is None and first_report["changes"] == []
        assert first_report["indicators"]["19"] == "17820"
        assert first_report["ri"]["rows"][0]["code"] == "2.2.1"
        second = await save("provision_reduce", 1000, first)
        assert (await client.get(f"drafts/{first['id']}/report")).status_code == 409
        report = await _report(client, second)
        assert report["previous"]["digest"] == first["digest"]
        assert report["indicators"] == first_report["indicators"]
        assert {(x["section"], x["code"], x["delta"]) for x in report["changes"]} == {
            ("RI", "2.2.1", "-1000"), ("RI", "2.2.1.1", "1000")}
        third = await save("provision_reduce", 3000, second)
        revised = await _report(client, third)
        assert revised["revision"] == 3 and revised["previous"]["draft_id"] == second["id"]
        assert revised["indicators"]["19"] == "17460"
        assert next(x for x in revised["changes"] if x["section"] == "main" and x["code"] == "19") == {
            "section": "main", "code": "19", "field": "amount",
            "previous": "17820", "current": "17460", "delta": "-360"}
        assert (await client.get(f"drafts/{first['id']}")).json() == first
        assert (await client.get(f"drafts/{second['id']}")).json() == second
        assert len((await client.get("status")).json()["drafts"]) == 3


async def test_report_rechecks_company_read_permission_and_new_book_entries(profit_db):
    db = profit_db
    c, u = await setup(db)
    other, outsider = await setup(db)
    _, reader = await setup(db, months=0)
    await rights(db, c, reader, permissions=(READ,))
    await db.commit()
    async with api(db, c, u) as client:
        p = await ok(client, "profiles", profile())
        saved = await ok(client, "drafts", await request(client, calc(p)))
    path = f"drafts/{saved['id']}/report"
    async with api(db, other, outsider) as client:
        assert (await client.get(path)).status_code == 404
    async with api(db, c, outsider) as client:
        assert (await client.get(path)).status_code == 403
    async with api(db, c, None) as client:
        assert (await client.get(path)).status_code == 401
    async with api(db, c, reader) as client:
        assert (await _report(client, saved))["indicators"]["19"] == "0"
        await post_pair(db, c.id, u.id, date(2026, 5, 1), "361", "702", "1000.00")
        await db.commit()
        assert (await client.get(path)).status_code == 409
        assert (await client.get(f"drafts/{saved['id']}")).json() == saved


async def test_unallocated_difference_requires_correction_before_reporting(profit_db):
    db = profit_db
    c, u = await setup(db)
    async with api(db, c, u) as client:
        p = await ok(client, "profiles", profile())
        old = dict(kind="increase", amount=1000, source="Документ 1", line="Стаття 1")
        draft = await ok(client, "drafts", await request(client, calc(p, adjustments=[old])))
        assert (await client.get(f"drafts/{draft['id']}/report")).status_code == 409
        update = calc(p, adjustments=[{**old, "kind": "provision_create"}])
        fixed = await ok(client, "drafts", await request(
            client, update, replaces_id=draft["id"], reason="Визначено рядок РІ"))
        report = await _report(client, fixed)
        assert report["ri"]["rows"][0]["code"] == "2.1.1"
        assert report["compared_sections"] == ["main"] and report["changes"] == []


async def test_posted_asset_am_to_ri_to_main_report(profit_db):
    db = profit_db
    asset, actor, _ = await _fixture(db)
    company = await db.get(Company, asset.company_id)
    await rights(db, company, actor)
    await _commission(db, asset, actor)
    await _charge(db, asset, actor, date(2026, 2, 28))
    await _charge(db, asset, actor, date(2026, 3, 31))
    await post_pair(db, company.id, actor.id, date(2026, 2, 17), "361", "702", "100000.00")
    await db.commit()
    async with api(db, company, actor) as client:
        p = await ok(client, "profiles", profile(prior_income="42000000"))
        facts = calc(p, period_end="2026-03-31", assets=[dict(
            asset_id=asset.id, tax_group=4, business_use=True, no_special_rules=True, source="Акт 1")])
        draft = await ok(client, "drafts", await request(client, facts))
        report = await _report(client, draft)
        assert report["am"]["a17"]["tax"] == "4000"
        assert report["ri"]["totals"] == {"01": "6667", "02": "4000", "03": "2667"}
        assert report["indicators"]["19"] == "17280"
