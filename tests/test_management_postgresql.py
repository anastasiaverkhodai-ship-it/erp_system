"""Private PostgreSQL, actual JWT, real postings, no ERP production connection."""
import asyncio
from copy import deepcopy
from pathlib import Path
from contextlib import asynccontextmanager
from datetime import date
from uuid import uuid4

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from management_fixtures import _profit_runtime, _management_runtime, management_db
from test_profit_tax_postgresql import api, rights
from test_profit_tax_ledger_postgresql import post_pair, seed_profit_company
from test_management_sales_postgresql import _sale
from app.models.department import Department
from app.models.journal_entry import JournalEntry
from app.models.management import ManagementCenter, ManagementReport
from app.services.management import fingerprint


pytestmark = pytest.mark.asyncio
READ = ("journal_entries.read", "reports.read")
WRITE = (*READ, "companies.update", "journal_entries.approve")
FULL = (*WRITE, "employees.read", "products.read", "counterparties.read", "trade_documents.read",
        "trade_documents.allocations.read", "documents.read")
DAY = date(2026, 3, 5)
RANGE = dict(start="2026-03-01", end="2026-03-31")


@asynccontextmanager
async def client_for(db, company, user):
    async with api(db, company, user) as client:
        client.base_url = f"https://example.test/api/v1/companies/{company.id}/management/"
        yield client


async def call(client, path, data=None, status=200):
    response = await (client.get(path) if data is None else client.post(path, json=data))
    assert response.status_code == status, (path, response.status_code, response.text[:260])
    if status == 200:
        assert response.headers["cache-control"] == "no-store"
    return response.json()


async def setup(db, permissions=FULL, **kwargs):
    company, user = await seed_profit_company(db)
    await rights(db, company, user, permissions, **kwargs)
    unit = Department(company_id=company.id, created_by=user.id, name="Продажі", code="SALE")
    db.add(unit)
    await db.commit()
    return company, user, unit


def center(code, kind="profit", **extra):
    return dict(code=code, kind=kind, name="Центр " + code, request_key=uuid4().hex, **extra)


def rule(line, *targets, method="direct", behavior=None, by_line=False):
    key = "journal_line_id" if by_line else "account_id"
    return {key: line[key], "targets": [dict(center_id=t["id"]) for t in targets],
            "method": method, "behavior": behavior}


def to_save(preview, **kwargs):
    assert preview["digest"] == fingerprint({k: v for k, v in preview.items() if k != "digest"})
    return dict(report=preview["input"], expected_digest=preview["digest"], request_key=uuid4().hex, **kwargs)


async def test_centers_link_department_revision_rollback_protection_and_cross_company(management_db):
    db = management_db
    company, user, unit = await setup(db)
    other, owner, foreign = await setup(db)
    async with client_for(db, company, user) as client:
        status = await call(client, "status")
        assert status["can_sales"] and status["can_save"] and status["can_configure"]
        assert [x["id"] for x in status["departments"]] == [unit.id]
        await call(client, "centers", center("FOO", department_id=foreign.id), 409)
        data = center("п-1", department_id=unit.id)
        a, b = await asyncio.gather(call(client, "centers", data), call(client, "centers", data))
        assert a == b and a["code"] == "П-1" and a["department"]["id"] == unit.id
        await call(client, "centers", {**data, "code": "OTHER"}, 409)
        await call(client, "centers", center("П-1"), 409)
        second = await call(client, "centers", center("П-1", "cost", replaces_id=a["id"],
                                                    reason="Зміна відповідальності"))
        assert second["revision"] == 2 and second["kind"] == "cost"
        await call(client, "centers", center("П-1", replaces_id=a["id"], reason="Застаріла версія"), 409)
        assert (await call(client, "status"))["centers"] == [second]
        closed = await call(client, "centers", center("П-1", "cost", replaces_id=second["id"],
                                                      reason="Припинення роботи", active=False))
        assert not closed["active"]
        assert (await call(client, "status"))["centers"] == [closed]
    async with client_for(db, other, owner) as client:
        assert not (await call(client, "status"))["centers"]
        assert (await call(client, "centers", center("п-1")))["revision"] == 1
    assert (await db.get(ManagementCenter, a["id"])).name == data["name"]
    for table in ("management_centers", "management_reports"):
        for sql in (f"DELETE FROM {table}", f"UPDATE {table} SET revision=revision", f"TRUNCATE {table}"):
            with pytest.raises(DBAPIError):
                async with db.begin_nested():
                    await db.execute(text(sql))


async def test_report_drivers_profit_sales_snapshot_and_revision_history(management_db):
    db = management_db
    c, u, unit = await setup(db)
    product, buyer, *_ = await _sale(db, c, u, vat=True)
    await post_pair(db, c.id, u.id, DAY, "92", "631", "10.01")
    await post_pair(db, c.id, u.id, DAY, "93", "631", "5.00")
    await post_pair(db, c.id, u.id, DAY, "98", "641", "4.50")
    await db.commit()

    async def journals():
        return list(await db.scalars(select(JournalEntry.id).where(JournalEntry.company_id == c.id)
                                     .order_by(JournalEntry.id)))

    before = await journals()
    async with client_for(db, c, u) as client:
        a = await call(client, "centers", center("SALES", department_id=unit.id))
        b = await call(client, "centers", center("COMMON", "cost"))
        initial = await call(client, "preview", RANGE)
        assert initial["unassigned_lines"] == len(initial["lines"]) and not initial["complete"]
        assert initial["totals"]["contribution"] is None
        await call(client, "reports", to_save(initial), 409)
        lines = {item["category"]: item for item in initial["lines"]}
        rules = [
            rule(lines["revenue"], a), rule(lines["cogs"], a, behavior="variable"),
            rule(lines["selling"], b, behavior="variable"),
            rule(lines["administrative"], a, b, method="direct_cost", behavior="fixed"),
            rule(lines["profit_tax"], a),
        ]
        data = dict(**RANGE, assignments=rules, include_departments=True)
        preview = await call(client, "preview", data)
        assert preview["complete"] and preview["reconciled"] and not preview["warnings"]
        assert len(preview["departments"]) == 2
        expected = dict(revenue="100.00", cogs="60.00", gross_profit="40.00", gross_profit_pct="40.00",
                        variable="65.00", fixed="10.01", contribution="35.00", contribution_pct="35.00",
                        operating_profit="24.99", profit_before_tax="24.99", net_profit="20.49")
        assert expected.items() <= preview["totals"].items()
        details = next(x for x in preview["lines"] if x["category"] == "administrative")
        assert [x["amount"] for x in details["parts"]] == ["9.24", "0.77"]
        assert [x["basis"] for x in details["parts"]] == ["60.00", "5.00"]
        sales = await call(client, "sales", dict(report=data, expected_digest=preview["digest"]))
        assert sales["products"][0]["id"] == product.id and sales["customers"][0]["id"] == buyer.id
        assert sales["products"][0]["gross_profit"] == preview["totals"]["gross_profit"]
        save = to_save(preview)
        x, y = await asyncio.gather(call(client, "reports", save), call(client, "reports", save))
        assert x == y and x["revision"] == 1 and x["report"] == preview
        assert (await call(client, f"reports/{x['id']}")) == x
        await call(client, "reports", to_save(preview), 409)
        await call(client, "reports", {**save, "expected_digest": "0"*64}, 409)
        new_data = dict(data, assignments=[*rules[:3], dict(rules[3], method="revenue"), rules[4]])
        revised = await call(client, "preview", new_data)
        assert revised["totals"] == preview["totals"]
        assert revised["centers"] != preview["centers"]
        z = await call(client, "reports", to_save(revised, replaces_id=x["id"], reason="За виручкою"))
        assert z["revision"] == 2
        assert (await call(client, "reports", save)) == x
        assert len((await call(client, "status"))["reports"]) == 2
        assert await journals() == before
        await post_pair(db, c.id, u.id, DAY, "92", "631", "3.00")
        await db.commit()
        await call(client, "reports", to_save(revised, replaces_id=z["id"], reason="Нові обороти"), 409)
        assert (await call(client, f"reports/{z['id']}")) == z
        updated = await call(client, "preview", new_data)
        assert updated["totals"]["net_profit"] == "17.49"
    other, owner, _ = await setup(db)
    async with client_for(db, other, owner) as client:
        await call(client, f"reports/{z['id']}", status=404)
        assert not (await call(client, "status"))["reports"]


@pytest.mark.parametrize("permissions,linked,active", [
    (READ[:1], True, True), (READ[1:], True, True), (FULL, False, True), (FULL, True, False),
])
async def test_role_and_membership_are_required(management_db, permissions, linked, active):
    db = management_db
    c, u, _ = await setup(db, permissions, linked=linked, active=active)
    async with client_for(db, c, u) as client:
        await call(client, "status", status=403)
        await call(client, "preview", RANGE, 403)


async def test_foreign_stale_and_duplicate_inputs_cannot_enter_the_report(management_db):
    db = management_db
    c, u, dept = await setup(db)
    other, owner, _ = await setup(db)
    await post_pair(db, c.id, u.id, DAY, "361", "702", "1.00")
    await db.commit()
    async with client_for(db, other, owner) as client:
        foreign = await call(client, "centers", center("Z"))
    async with client_for(db, c, u) as client:
        a = await call(client, "centers", center("REV", department_id=dept.id))
        line, = (await call(client, "preview", RANGE))["lines"]
        for invalid in [rule(line, foreign), dict(rule(line, a), account_id=2147483647)]:
            await call(client, "preview", dict(**RANGE, assignments=[invalid]), 409)
        test_rule = rule(line, a)
        for changes in (dict(amount="2.00"), dict(assignments=[test_rule, test_rule]), dict(start="2026-04-31"),
                        dict(start="2026-04-01"), dict(include_departments=1)):
            await call(client, "preview", {**RANGE, **changes}, 422)
        duplicate = await client.post("preview", content='{"start":"2026-03-01","start":"2026-03-02"}',
                                      headers={"content-type":"application/json"})
        assert duplicate.status_code == 422
        assert (await client.post("preview", content="{}")).status_code == 415
        view = await call(client, "preview", dict(**RANGE, assignments=[test_rule], include_departments=True))
        saved = await call(client, "reports", to_save(view))
        await call(client, "centers", center("REV", replaces_id=a["id"], reason="Переведення"))
        await call(client, "preview", view["input"], 409)
        assert (await call(client, f"reports/{saved['id']}"))["report"] == view
    _, reader = await seed_profit_company(db)
    await rights(db, c, reader, READ)
    await db.commit()
    async with client_for(db, c, reader) as client:
        meta = await call(client, "status")
        assert all(not meta[k] for k in ("departments", "reports", "can_sales", "can_configure", "can_save"))
        await call(client, "centers", center("X"), 403)
        await call(client, "reports", to_save(view), 403)
        await call(client, "preview", view["input"], 403)
        await call(client, "sales", dict(report=RANGE, expected_digest=view["digest"]), 403)
        await call(client, f"reports/{saved['id']}", status=404)
        assert not (await call(client, "preview", RANGE))["complete"]
    async with client_for(db, c, None) as client:
        await call(client, "status", status=401)
    async with client_for(db, c, owner) as client:
        await call(client, "status", status=403)


async def test_direct_sql_wrong_actor_and_unverified_report_refused(management_db):
    db = management_db
    c, actor, _ = await setup(db)
    _, outsider = await seed_profit_company(db)
    await db.commit()
    with pytest.raises(DBAPIError) as denied:
        async with db.begin_nested():
            db.add(ManagementCenter(company_id=c.id, code="A", name="A", revision=1, active=True, kind="profit",
                                    actor_id=outsider.id, request_hash="a"*64, request_key=uuid4().hex))
            await db.flush()
    assert denied.value.orig.sqlstate == "42501"
    with pytest.raises(DBAPIError) as invalid:
        async with db.begin_nested():
            db.add(ManagementReport(company_id=c.id, period_start=DAY, period_end=DAY, revision=1, payload={},
                                    include_departments=False, actor_id=actor.id, digest="0"*64,
                                    request_hash="b"*64, request_key=uuid4().hex))
            await db.flush()
    assert invalid.value.orig.sqlstate == "23514"


async def test_runtime_preflight_and_foreign_snapshot_rejected_in_database(management_db):
    db = management_db
    script = Path(__file__).resolve().parents[1] / "scripts/check_management_access.sql"
    assert not (await db.execute(text(script.read_text()))).all()
    c, actor, _ = await setup(db)
    other, manager, _ = await setup(db)
    await post_pair(db, c.id, actor.id, DAY, "361", "702", "40.00")
    await db.commit()
    async with client_for(db, other, manager) as client:
        foreign = await call(client, "centers", center("F"))
    async with client_for(db, c, actor) as client:
        local = await call(client, "centers", center("L"))
        first = await call(client, "preview", RANGE)
        report = await call(client, "preview", dict(**RANGE, assignments=[rule(first["lines"][0], local)]))
    report.pop("digest")
    for alteration in ("foreign_center", "bad_total", "duplicate", "missing_entry"):
        payload = deepcopy(report)
        line = payload["lines"][0]
        if alteration == "foreign_center":
            line["parts"][0]["center_id"] = foreign["id"]
        elif alteration == "bad_total":
            line["parts"][0]["amount"] = "40.01"
        elif alteration == "duplicate":
            payload["lines"].append(deepcopy(line))
        else:
            line["journal_entry_id"] = 2147483647
        with pytest.raises(DBAPIError) as invalid:
            async with db.begin_nested():
                db.add(ManagementReport(company_id=c.id, period_start=DAY.replace(day=1), period_end=DAY.replace(day=31),
                                        revision=1, payload=payload, include_departments=False, actor_id=actor.id,
                                        digest=fingerprint(payload), request_hash="b"*64, request_key=uuid4().hex))
                await db.flush()
        assert invalid.value.orig.sqlstate == "23514"
        assert "Invalid management source or allocation" in str(invalid.value.orig)
