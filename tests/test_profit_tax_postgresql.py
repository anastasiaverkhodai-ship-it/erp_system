"""Requests go through real JWT, company roles, migrated PostgreSQL and posting."""
import asyncio
from contextlib import asynccontextmanager
from datetime import date
from unittest.mock import patch
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker

from profit_tax_fixtures import _profit_runtime, profit_db
from test_profit_tax_ledger_postgresql import _open_month, post_pair, seed_profit_company
from app.core.database import get_db
from app.core.security import create_access_token
from app.main import app
from app.models.permission import Permission
from app.models.rbac import role_permissions
from app.models.role import Role
from app.models.user_company import user_companies
from app.models.user_company_role import UserCompanyRole

pytestmark = pytest.mark.asyncio
READ, CONFIGURE, SAVE = "journal_entries.read", "companies.update", "journal_entries.approve"
RIGHTS = (READ, CONFIGURE, SAVE)


async def rights(db, c, u, permissions=RIGHTS, *, linked=True, active=True):
    if linked:
        await db.execute(user_companies.insert().values(company_id=c.id, user_id=u.id))
    role = Role(name="profit_" + uuid4().hex)
    db.add(role)
    await db.flush()
    for name in permissions:
        p = await db.scalar(select(Permission).where(Permission.name == name))
        if not p:
            p = Permission(name=name)
            db.add(p)
            await db.flush()
        await db.execute(role_permissions.insert().values(role_id=role.id, permission_id=p.id))
    db.add(UserCompanyRole(user_id=u.id, company_id=c.id, role_id=role.id, is_active=active))
    await db.flush()


async def setup(db, months=12, **kwargs):
    c, u = await seed_profit_company(db)
    await rights(db, c, u, **kwargs)
    for m in range(1, months + 1):
        await _open_month(db, c.id, date(2026, m, 1))
    await db.commit()
    return c, u


@asynccontextmanager
async def api(db, c, u):
    factory = async_sessionmaker(db.bind, expire_on_commit=False)

    async def session():
        async with factory() as conn:
            yield conn

    headers = {"Authorization": "Bearer " + create_access_token(u.id)} if u else {}
    with patch.dict(app.dependency_overrides, {get_db: session}, clear=True):
        async with AsyncClient(transport=ASGITransport(app=app), headers=headers,
                base_url=f"https://example.test/api/v1/companies/{c.id}/profit-tax/") as client:
            yield client


def profile(**kwargs):
    return dict(dict(tax_year=2026, regime="standard_resident", prior_income="2000000.00",
                     source="SYNTHETIC 2025", request_key=uuid4().hex), **kwargs)


def calc(p, **kwargs):
    return dict(dict(profile_id=p["id"], period_end="2026-12-31", adjustments=[],
                     differences_checked=True, differences_mode="all"), **kwargs)


async def ok(client, resource, data):
    response = await client.post(resource, json=data)
    assert response.status_code == 200, response.text[:360]
    assert response.headers["X-ERP-Filing-Status"] == "BLOCKED"
    return response.json()


async def request(client, facts, **kwargs):
    view = await ok(client, "preview", facts)
    return dict(calculation=facts, expected_digest=view["digest"], request_key=uuid4().hex, **kwargs)


async def test_real_ledger_concurrent_retry_and_amendment(profit_db):
    db = profit_db
    c, u = await setup(db)
    await post_pair(db, c.id, u.id, date(2026, 2, 28), "361", "702", "1000000.00")
    await post_pair(db, c.id, u.id, date(2026, 3, 31), "92", "631", "700000.00")
    await db.commit()
    async with api(db, c, u) as client:
        config = profile()
        p = await ok(client, "profiles", config)
        assert await ok(client, "profiles", config) == p
        assert p["periods"] == ["2026-12-31"]
        assert (await client.post("profiles", json=dict(config, source="Another"))).status_code == 409
        facts = calc(p)
        save = await request(client, facts)
        a, b = await asyncio.gather(ok(client, "drafts", save), ok(client, "drafts", save))
        assert a == b
        assert a["payload"]["indicators"] == {
            "01": "1000000", "02": "300000", "03": "0", "04": "300000",
            "06": "54000", "17": "54000", "18": "0", "19": "54000",
        }
        assert a["payload"]["official_generation"] == "BLOCKED"
        assert (await client.post("drafts", json=dict(save, request_key=uuid4().hex))).status_code == 409
        changes = [dict(kind="increase", source="Акт 1", line="рядок 1", amount=1000),
                   dict(kind="loss", source="Рік 2025", line="рядок 2", amount=5000)]
        correction = await request(client, calc(p, adjustments=changes), replaces_id=a["id"],
                                   reason="Додано різниці")
        second = await ok(client, "drafts", correction)
        assert second["revision"] == 2 and second["payload"]["indicators"]["19"] == "53280"
        assert (await client.get(f"drafts/{a['id']}")).json() == a
        status = (await client.get("status")).json()
        assert status["can_save"] and status["can_configure"] and len(status["drafts"]) == 2
        updated = await ok(client, "profiles", profile(replaces_id=p["id"], reason="Річний звіт",
                                                       prior_income="40000000.01"))
        assert updated["revision"] == 2 and len(updated["periods"]) == 4
        assert (await client.post("preview", json=facts)).status_code == 409


async def test_cumulative_dependency_and_stale_preview(profit_db):
    db = profit_db
    c, u = await setup(db)
    await post_pair(db, c.id, u.id, date(2026, 1, 15), "361", "702", "100000.00")
    await post_pair(db, c.id, u.id, date(2026, 4, 15), "92", "631", "50000.00")
    await db.commit()
    async with api(db, c, u) as client:
        p = await ok(client, "profiles", profile(prior_income="50000000"))
        q1 = calc(p, period_end="2026-03-31")
        half = calc(p, period_end="2026-06-30")
        assert (await client.post("preview", json=half)).status_code == 409
        first = await ok(client, "drafts", await request(client, q1))
        half["previous_draft_id"] = first["id"]
        second = await ok(client, "drafts", await request(client, half))
        assert second["payload"]["indicators"]["18"] == "18000"
        assert second["payload"]["indicators"]["19"] == "-9000"
        nine = calc(p, period_end="2026-09-30", previous_draft_id=second["id"])
        pending = await request(client, nine)
        await post_pair(db, c.id, u.id, date(2026, 7, 21), "361", "702", "1000.00")
        await db.commit()
        assert (await client.post("drafts", json=pending)).status_code == 409
        await post_pair(db, c.id, u.id, date(2026, 3, 1), "361", "702", "1000.00")
        await db.commit()
        assert (await client.post("preview", json=nine)).status_code == 409
        revised = await ok(client, "drafts", await request(
            client, q1, replaces_id=first["id"], reason="Додатковий документ"))
        assert (await client.post("preview", json=half)).status_code == 409
        half["previous_draft_id"] = revised["id"]
        assert (await ok(client, "preview", half))["payload"]["indicators"]["18"] == "18180"
        assert (await client.post("preview", json=nine)).status_code == 409


@pytest.mark.parametrize("linked,active,permissions,code", [
    (True, True, (READ,), 200), (False, True, RIGHTS, 403), (True, False, RIGHTS, 403),
    (True, True, (CONFIGURE, SAVE), 403),
])
async def test_access(profit_db, linked, active, permissions, code):
    db = profit_db
    c, u = await setup(db, months=0, linked=linked, active=active, permissions=permissions)
    async with api(db, c, u) as client:
        status = await client.get("status")
        assert status.status_code == code
        if code == 200:
            assert not status.json()["can_save"] and not status.json()["can_configure"]
        assert (await client.post("profiles", json=profile())).status_code == 403
        assert (await client.post("drafts", json=dict(calculation=calc({"id": 1}),
                request_key=uuid4().hex, expected_digest="0"*64))).status_code == 403


async def test_reads_cannot_cross_companies_and_history_is_immutable(profit_db):
    db = profit_db
    c, u = await setup(db)
    other, outsider = await setup(db)
    async with api(db, c, None) as client:
        assert (await client.get("status")).status_code == 401
    async with api(db, c, outsider) as client:
        assert (await client.get("status")).status_code == 403
    async with api(db, c, u) as client:
        p = await ok(client, "profiles", profile())
        a = await ok(client, "drafts", await request(client, calc(p)))
    async with api(db, other, outsider) as client:
        assert (await client.get(f"drafts/{a['id']}")).status_code == 404
        assert (await client.post("preview", json=calc(p))).status_code == 409
    for table, key in [("profit_tax_profiles", p["id"]), ("profit_tax_drafts", a["id"])]:
        for stmt in (f"UPDATE {table} SET revision = 2 WHERE id=:key",
                     f"DELETE FROM {table} WHERE id=:key", f"TRUNCATE {table}"):
            with pytest.raises(DBAPIError):
                async with db.begin_nested():
                    await db.execute(text(stmt), {"key": key})
        assert await db.scalar(text(f"SELECT revision FROM {table} WHERE id=:key"), {"key": key}) == 1


async def test_no_incomplete_or_draft_ledger_or_ambiguous_request(profit_db):
    db = profit_db
    c, u = await setup(db, 11)
    async with api(db, c, u) as client:
        response = await client.post("profiles", content='{"tax_year":2026,"tax_year":2025}',
                                     headers={"Content-Type": "application/json"})
        assert response.status_code == 422
        assert (await client.post("profiles", content="bad")).status_code == 415
        p = await ok(client, "profiles", profile())
        assert (await client.post("preview", json=calc(p))).status_code == 409
        await post_pair(db, c.id, u.id, date(2026, 12, 1), "361", "702", "1000.00", draft=True)
        await db.commit()
        assert (await client.post("preview", json=calc(p))).status_code == 409
        assert (await client.get("status")).json()["drafts"] == []


async def test_tax_reconciliation_partial_payment_reversal_and_unsupported(profit_db):
    from app.services.accounting_reversal import reverse_journal_entry
    db = profit_db
    c, u = await setup(db)
    when = date(2026, 12, 31)

    async def record(dr, cr, amount):
        entry = await post_pair(db, c.id, u.id, when, dr, cr, amount)
        await db.commit()
        return entry.id

    await record("361", "702", "1000.00")
    async with api(db, c, u) as client:
        p = await ok(client, "profiles", profile())
        a = await ok(client, "drafts", await request(client, calc(p)))
        url = f"drafts/{a['id']}/reconciliation"
        assert (await client.get(url)).json()["difference"] == "180.00"
        first = await record("98", "641", "100.00")
        await record("641", "311", "100.00")
        assert (await client.get(url)).json()["difference"] == "80.00"
        second = await record("98", "641", "80.00")
        view = (await client.get(url)).json()
        assert view["status"] == "matched" and view["journal_ids"] == [first, second]
        await reverse_journal_entry(db, c.id, second, when, u.id)
        await db.commit()
        assert (await client.get(url)).json()["difference"] == "80.00"
        await record("98", "631", "80.00")
        assert (await client.get(url)).status_code == 409
        assert (await client.get(f"drafts/{a['id']}")).json() == a


async def test_runtime_preflight_under_scoped_role(profit_db):
    from pathlib import Path
    sql = Path(__file__).resolve().parents[1] / "scripts" / "check_profit_tax_access.sql"
    assert (await profit_db.execute(text(sql.read_text(encoding="utf-8")))).all() == []


async def test_direct_sql_rejects_unlinked_actor_and_wrong_revision(profit_db):
    db = profit_db
    company, user = await setup(db, 0)
    _, outsider = await setup(db, 0)
    stmt = text("""
        INSERT INTO profit_tax_profiles
            (company_id, actor_id, tax_year, regime, prior_income, source,
             revision, reason, request_key, request_hash)
        VALUES (:cid, :uid, 2026, 'standard_resident', 0, 'test', :rev, :reason,
                'test-entry', repeat('0',64))
    """)
    for actor, revision, state in [(outsider.id, 1, '42501'), (user.id, 2, '23514')]:
        with pytest.raises(DBAPIError) as error:
            async with db.begin_nested():
                await db.execute(stmt, dict(cid=company.id, uid=actor, rev=revision,
                                            reason="synthetic" if revision > 1 else None))
        assert error.value.orig.sqlstate == state
    async with api(db, company, user) as client:
        assert (await client.get("status")).json()["profile"] is None
