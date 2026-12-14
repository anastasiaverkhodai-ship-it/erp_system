"""One source from purchase to RI, AM, revisions and a signed change of tax."""
from datetime import date

import pytest

from profit_tax_fixtures import _profit_runtime, profit_db
from test_profit_tax_depreciation_postgresql import _fixture, _commission, _charge
from test_profit_tax_postgresql import api, calc, ok, post_pair, profile, request, setup

pytestmark = pytest.mark.asyncio


async def company_with_asset(db):
    c, u = await setup(db, months=6)
    asset, _, _ = await _fixture(db, tenant=(c, u))
    await _commission(db, asset, u)
    for when in (date(2026, 2, 28), date(2026, 3, 31)):
        await _charge(db, asset, u, when)
    await post_pair(db, c.id, u.id, date(2026, 3, 3), "361", "702", "100000.00")
    await db.commit()
    return c, u, asset


async def test_quarter_then_half_year_no_double_transfer_and_immutable_prior(profit_db):
    db = profit_db
    c, u, a = await company_with_asset(db)
    evidence = dict(asset_id=a.id, source="Акт ОЗ 140", tax_group=4,
                    business_use=True, no_special_rules=True)
    async with api(db, c, u) as client:
        p = await ok(client, "profiles", profile(prior_income=50000000))
        q = calc(p, period_end="2026-03-31", assets=[evidence])
        save = await request(client, q)
        first = await ok(client, "drafts", save)
        assert first == await ok(client, "drafts", save)
        assert first["payload"]["am"]["rows"][0]["asset_ids"] == [a.id]
        assert first["payload"]["ri"]["totals"] == {"01": "6667", "02": "4000", "03": "2667"}
        assert first["payload"]["indicators"]["04"] == "96000"
        assert first["payload"]["indicators"]["19"] == "17280"
        half = dict(q, period_end="2026-06-30", previous_draft_id=first["id"])
        assert (await client.post("preview", json=half)).status_code == 409
        for when in (date(2026, 4, 30), date(2026, 5, 31), date(2026, 6, 30)):
            await _charge(db, a, u, when)
        await db.commit()
        second = await ok(client, "drafts", await request(client, half))
        payload = second["payload"]
        assert payload["am"]["a17"]["tax"] == "10000"
        assert payload["indicators"]["18"] == "17280"
        assert payload["indicators"]["19"] == "-1080"
        assert payload["ri"]["totals"]["03"] == payload["indicators"]["03"] == "6667"
        correction = dict(q, adjustments=[dict(kind="loss", amount=1000, source="Звіт 2025", line="3.2.4")])
        revised = await ok(client, "drafts", await request(client, correction,
                           replaces_id=first["id"], reason="Уточнення суми збитку"))
        assert revised["payload"]["indicators"]["19"] == "17100"
        assert (await client.post("preview", json=half)).status_code == 409
        assert (await client.get(f"drafts/{first['id']}")).json() == first
        half.update(previous_draft_id=revised["id"], adjustments=correction["adjustments"])
        current = await ok(client, "preview", half)
        assert current["payload"]["indicators"]["18"] == "17100"
        assert current["payload"]["indicators"]["19"] == "-1080"


async def test_incomplete_duplicate_tampered_and_foreign_am_blocked(profit_db):
    db = profit_db
    c, u, a = await company_with_asset(db)
    _, _, foreign = await company_with_asset(db)
    evidence = dict(asset_id=a.id, source="Акт ОЗ 140", tax_group=4,
                    business_use=True, no_special_rules=True)
    async with api(db, c, u) as client:
        p = await ok(client, "profiles", profile(prior_income=50000000))
        facts = calc(p, period_end="2026-03-31", assets=[evidence])
        save = await request(client, facts)
        for assets, code in (([], 409), ([evidence, evidence], 422),
                ([dict(evidence, asset_id=foreign.id)], 409), ([dict(evidence, business_use=False)], 409),
                ([dict(evidence, tax_group=6)], 409), ([dict(evidence, tax_total=999)], 422)):
            assert (await client.post("preview", json=dict(facts, assets=assets))).status_code == code
        save["calculation"]["assets"] = [dict(evidence, source="Підміна акту")]
        assert (await client.post("drafts", json=save)).status_code == 409
        assert (await client.get("status")).json()["drafts"] == []
