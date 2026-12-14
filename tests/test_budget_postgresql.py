"""Budget API, GL, authorization, retries and audit trail on a private PostgreSQL."""
import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import date
import json
from uuid import uuid4

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from budget_fixtures import _profit_runtime, _management_runtime, _budget_runtime, budget_db
from test_budget_analysis import example
from test_profit_tax_postgresql import api, rights
from test_profit_tax_ledger_postgresql import post_pair, seed_profit_company, _open_month
from app.models.budget import BudgetPlan
from app.models.journal_entry import JournalEntry
from app.services.accounting_reversal import reverse_journal_entry


pytestmark = pytest.mark.asyncio
READ = ("journal_entries.read", "reports.read")
FULL = (*READ, "journal_entries.approve")
DAY = date(2026, 1, 21)


async def setup(db, perms=FULL, **kwargs):
    company, actor = await seed_profit_company(db)
    await rights(db, company, actor, perms, **kwargs)
    await db.commit()
    return company, actor


@asynccontextmanager
async def client_for(db, company, user):
    async with api(db, company, user) as client:
        client.base_url = f"https://example.test/api/v1/companies/{company.id}/budget/"
        yield client


async def call(client, path, data=None, status=200):
    response = await (client.get(path) if data is None else client.post(path, json=data))
    assert response.status_code == status, (path, response.status_code, response.text[:260])
    if status == 200:
        assert response.headers["cache-control"] == "no-store"
    return response.json()


def command(**extra):
    return {**example(), "request_key": uuid4().hex, **extra}


async def test_two_parallel_retries_and_independent_versions(budget_db):
    db = budget_db
    c, u = await setup(db)
    async with client_for(db, c, u) as client:
        assert not (await call(client, "status"))["plans"]
        draft = await call(client, "preview", example())
        assert draft["totals"]["closing_cash"] == "-98.12"
        assert not (await call(client, "status"))["plans"]
        data = command()
        a, b = await asyncio.gather(call(client, "plans", data), call(client, "plans", data))
        assert a == b and a["revision"] == 1 and a["totals"] == draft["totals"]
        assert await call(client, "plans", {**data, "opening_cash": "10.00"}) == a
        await call(client, "plans", {**data, "year": 2027}, 409)
        await call(client, "plans", command(), 409)
        await call(client, "plans", command(replaces_id=a["id"]), 422)
        change = command(replaces_id=a["id"], reason="Після перегляду цін")
        await call(client, "plans", change, 409)
        change["months"][0]["sales"] = "75.03"
        revision = await call(client, "plans", change)
        assert revision["revision"] == 2 and revision["totals"]["sales"] == "1395.03"
        await call(client, "plans", {**change, "request_key": uuid4().hex}, 409)
        new = await call(client, "plans", command(scenario="Стрес", derived_from_id=revision["id"]))
        assert new["revision"] == 1 and new["derived_from_id"] == revision["id"]
        next_year = await call(client, "plans", command(year=2027, derived_from_id=a["id"]))
        assert next_year["revision"] == 1 and next_year["year"] == 2027
        assert await call(client, f"plans/{a['id']}") == a
        assert await call(client, "plans", data) == a
        assert [p["id"] for p in (await call(client, "status"))["plans"]] == [
            next_year["id"], new["id"], revision["id"], a["id"]]
    assert (await db.get(BudgetPlan, a["id"])).payload["months"][0]["sales"] == "120.00"


async def test_real_postings_cumulative_comparison_and_rolling_estimate(budget_db):
    db = budget_db
    c, u = await setup(db)
    other, owner = await setup(db)
    await post_pair(db, other.id, owner.id, DAY, "361", "702", "9999999.99")
    for debit, credit, value in [
        ("361", "702", "120.00"), ("702", "641", "20.00"), ("281", "631", "40.01"),
        ("92", "661", "50.00"), ("93", "631", "10.00"), ("152", "631", "5.00"),
        ("104", "152", "5.00"), ("311", "361", "100.00"), ("301", "311", "50.00"),
        ("661", "311", "15.00"),
    ]:
        await post_pair(db, c.id, u.id, DAY, debit, credit, value)
    cash = await post_pair(db, c.id, u.id, DAY, "631", "311", "3.01")
    await db.commit()

    async def ledger_ids():
        return list(await db.scalars(select(JournalEntry.id).where(JournalEntry.company_id == c.id)
                                     .order_by(JournalEntry.id)))

    before = await ledger_ids()
    async with client_for(db, c, u) as client:
        saved = await call(client, "plans", command())
        path = f"plans/{saved['id']}/analysis"
        jan = await call(client, path, dict(through=1))
        assert not jan["warnings"]
        assert {k: v["actual"] for k, v in jan["totals"].items()} == {
            "sales": "100.00", "purchases": "40.01", "payroll": "50.00", "opex": "60.00",
            "capex": "5.00", "cash_in": "100.00", "cash_out": "18.01", "net_flow": "81.99"}
        assert jan["totals"]["sales"]["forecast"] == "1420.00"
        assert jan["totals"]["purchases"]["variance"] == "-29.99"
        assert jan["forecast_closing_cash"] == "-7.12"
        assert set(s["journal_entry_id"] for s in jan["sources"]) <= set(before)
        assert before == await ledger_ids()
        feb = await call(client, path, dict(through=2))
        assert feb["unavailable_months"] == [2] and feb["totals"]["sales"]["actual"] is None
        assert feb["forecast_closing_cash"] == jan["forecast_closing_cash"]
        day = date(2026, 2, 1)
        await _open_month(db, c.id, day)
        await reverse_journal_entry(db, c.id, cash.id, day, u.id)
        await db.commit()
        feb = await call(client, path, dict(through=2))
        assert not feb["warnings"]
        assert feb["months"][1]["metrics"]["cash_out"]["actual"] == "-3.01"
        assert feb["totals"]["cash_out"]["actual"] == "15.00"
        assert feb["totals"]["sales"]["variance"] == "-140.00"
        assert await call(client, path, dict(through=1)) == jan
        assert await call(client, f"plans/{saved['id']}") == saved
        await post_pair(db, c.id, u.id, day, "361", "702", "15", draft=True)
        await db.commit()
        with_draft = await call(client, path, dict(through=2))
        assert with_draft["unavailable_months"] == [2]
        assert with_draft["totals"]["cash_out"]["actual"] is None
        assert with_draft["months"][1]["metrics"]["cash_out"]["forecast"] == "30.01"


async def test_company_boundary_copy_history_and_foreign_budget(budget_db):
    db = budget_db
    first, a = await setup(db)
    second, b = await setup(db)
    data = command()
    async with client_for(db, first, a) as client:
        old = await call(client, "plans", data)
    async with client_for(db, second, b) as client:
        assert not (await call(client, "status"))["plans"]
        await call(client, f"plans/{old['id']}", None, 409)
        await call(client, f"plans/{old['id']}/analysis", dict(through=1), 409)
        await call(client, "plans", command(derived_from_id=old["id"]), 409)
        await call(client, "plans", command(replaces_id=old["id"], reason="Уточнення"), 409)
        own = await call(client, "plans", data)
        assert own["id"] != old["id"] and own["revision"] == 1
        await call(client, f"https://example.test/api/v1/companies/{first.id}/budget/status", None, 403)


@pytest.mark.parametrize("perms,kwargs", [
    (READ[:1], {}), (READ[1:], {}), (FULL, {"linked": False}), (FULL, {"active": False}),
])
async def test_unavailable_membership_and_missing_permissions(budget_db, perms, kwargs):
    c, u = await setup(budget_db, perms, **kwargs)
    async with client_for(budget_db, c, u) as client:
        await call(client, "status", None, 403)
        await call(client, "plans", command(), 403)
        await call(client, "preview", example(), 403)


async def test_authenticated_readonly_cannot_write_even_through_sql(budget_db):
    db = budget_db
    c, u = await setup(db, READ)
    async with client_for(db, c, None) as client:
        assert (await client.get("status")).status_code == 401
    async with client_for(db, c, u) as client:
        assert not (await call(client, "status"))["can_save"]
        assert (await call(client, "preview", example()))["totals"]["sales"] == "1440.00"
        await call(client, "plans", command(), 403)
    await deny_insert(db, c, u, "42501")


async def test_reject_injected_actuals_and_noncanonical_requests(budget_db):
    c, u = await setup(budget_db)
    async with client_for(budget_db, c, u) as client:
        await call(client, "plans", command(created_at="2000-01-01"), 422)
        await call(client, "plans", command(confirmed=True), 422)
        await call(client, "plans", command(actor_id=u.id), 422)
        response = await client.post("plans", content=b'{"year":2024,"year":2026}',
                                     headers={"content-type": "application/json"})
        assert response.status_code == 422 and "повтори" in response.json()["detail"]
        assert (await client.post("plans", content=b"{}")).status_code == 415
        assert not (await call(client, "status"))["plans"]
        saved = await call(client, "plans", command())
        path = f"plans/{saved['id']}/analysis"
        for injected in ({"sources": []}, {"sales": "10.00"}, {"company_id": 1}, {"through": True}):
            await call(client, path, {"through": 1, **injected}, 422)


async def deny_insert(db, c, u, state, *, source=None, payload=None, revision=1):
    from app.services.budget_analysis import canonical
    from app.schemas.budget import PlanInput

    with pytest.raises(DBAPIError) as failure:
        async with db.begin_nested():
            value = payload if payload is not None else canonical(PlanInput(**example()))
            await db.execute(text("""
                INSERT INTO budget_plans(company_id,actor_id,year,scenario,revision,derived_from_id,
                                         payload,request_key,request_hash)
                VALUES(:c,:u,2026,'Основний',:r,:source,CAST(:payload AS jsonb),:key,repeat('a',64))
            """), dict(c=c.id, u=u.id, r=revision, source=source, key=uuid4().hex,
                       payload=json.dumps(value, ensure_ascii=False)))
    assert failure.value.orig.sqlstate == state


async def test_db_rejects_bad_months_false_amounts_or_cross_company_source(budget_db):
    from app.services.budget_analysis import canonical
    from app.schemas.budget import PlanInput
    db = budget_db
    c, u = await setup(db)
    other, owner = await setup(db)
    async with client_for(db, other, owner) as client:
        saved = await call(client, "plans", command())
    await deny_insert(db, c, u, "23514", source=saved["id"])
    await deny_insert(db, c, u, "23514", revision=2)
    original = canonical(PlanInput(**example()))
    for patch in ({"month": 2}, {"sales": "0.001"}, {"payroll": None}, {"capex": "-0.01"},
                  {"cash_out": 1}, {"opening_cash": "3.00"}):
        data = deepcopy(original)
        data["months"][0].update(patch)
        await deny_insert(db, c, u, "23514", payload=data)
    for patch in ({"months": []}, {"year": 2025}, {"scenario": "Чужий"}, {"totals": {}}):
        await deny_insert(db, c, u, "23514", payload={**original, **patch})
    assert not await db.scalar(select(BudgetPlan.id).where(BudgetPlan.company_id == c.id))


async def test_history_cannot_be_edited_and_concurrent_replacements_do_not_overwrite(budget_db):
    db = budget_db
    c, u = await setup(db)
    async with client_for(db, c, u) as client:
        first = await call(client, "plans", command())
        commands = [command(replaces_id=first["id"], opening_cash=x, reason="Поповнення")
                    for x in ("888", "999")]
        responses = await asyncio.gather(*(client.post("plans", json=body) for body in commands))
        assert sorted(r.status_code for r in responses) == [200, 409]
        assert [p["revision"] for p in (await call(client, "status"))["plans"]] == [2, 1]
        assert await call(client, f"plans/{first['id']}") == first
    for sql in ("UPDATE budget_plans SET revision=revision", "DELETE FROM budget_plans", "TRUNCATE budget_plans"):
        with pytest.raises(DBAPIError) as failure:
            async with db.begin_nested():
                await db.execute(text(sql))
        assert failure.value.orig.sqlstate == "42501"


async def test_precreated_future_period_does_not_replace_plan_with_zero(budget_db, monkeypatch):
    from app.services import budget
    db = budget_db
    c, u = await setup(db)
    for m in (1, 2):
        await _open_month(db, c.id, date(2026, m, 1))
    await post_pair(db, c.id, u.id, DAY, "361", "702", "70.00")
    await db.commit()
    async with client_for(db, c, u) as client:
        saved = await call(client, "plans", command())
        path = f"plans/{saved['id']}/analysis"
        monkeypatch.setattr(budget, "_today", lambda: date(2025, 12, 31))
        future = await call(client, path, dict(through=2))
        assert not future["sources"] and future["unavailable_months"] == [1, 2]
        assert future["totals"]["sales"]["forecast"] == "1440.00"
        monkeypatch.setattr(budget, "_today", lambda: date(2026, 1, 24))
        during = await call(client, path, dict(through=2))
        assert during["as_of"] == "2026-01-24"
        assert during["unavailable_months"] == [2] and during["months"][0]["available"]
        assert any("ще триває" in note for note in during["warnings"])
        assert during["totals"]["sales"]["forecast"] == "1390.00"
        monkeypatch.setattr(budget, "_today", lambda: date(2026, 2, 28))
        end = await call(client, path, dict(through=2))
        assert not end["warnings"] and end["totals"]["sales"]["forecast"] == "1270.00"
