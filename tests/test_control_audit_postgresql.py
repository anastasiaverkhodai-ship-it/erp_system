"""Audit checks with real application privileges and the disposable cluster only."""
from datetime import date

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.services.control_audit import history
from app.services.management_analysis import ManagementError
from control_fixtures import (  # noqa: F401
    _profit_runtime, _management_runtime, _treasury_runtime, _fx_runtime, _reports_runtime, _control_runtime, control_db,
)
from test_profit_tax_ledger_postgresql import _open_month, post_pair, seed_profit_company
from test_profit_tax_postgresql import api, rights


pytestmark = pytest.mark.asyncio
DAY = date(2026, 6, 14)
ROUTE = "/api/v1/companies/{company_id}/reports/export/{fmt}"


async def _actor(db, uid):
    await db.execute(text("SELECT set_config('erp.actor_id',:uid,true)"), {"uid": str(uid)})


async def _access(db, cid, uid, action, status, route=ROUTE, ref="17"):
    await db.execute(text("SELECT erp_control_access(:cid,:actor,:endpoint,:status,:action,:ref)"),
                     dict(cid=cid, actor=uid, endpoint=route, status=status, action=action, ref=ref))


async def test_company_scoped_ledger_details_and_actor(control_db):
    db = control_db
    c, u = await seed_profit_company(db)
    other, owner = await seed_profit_company(db)
    await rights(db, c, u)
    await post_pair(db, other.id, owner.id, DAY, "311", "361", "321.45")
    await _actor(db, u.id)
    entry = await post_pair(db, c.id, u.id, DAY, "311", "361", "478.16")
    await db.commit()
    events = await history(db, c.id)
    assert events and all(a["id"] > b["id"] for a, b in zip(events, events[1:]))
    assert {"companies", "accounts", "accounting_periods", "journal_entries", "journal_entry_lines",
            "user_company_roles", "user_companies"} <= {x["entity"] for x in events}
    actor_rows = await history(db, c.id, actor_id=u.id)
    lines = await history(db, c.id, entity="journal_entry_lines", actor_id=u.id)
    assert len(lines) == 2 and all(r in actor_rows for r in lines)
    assert all(r["operation"] == "INSERT" and "account_id" in r["changed"] for r in lines)
    assert not await history(db, other.id, actor_id=u.id)
    assert not set(x["id"] for x in events).intersection(x["id"] for x in await history(db, other.id))
    journal = [x for x in events if x["entity"] == "journal_entries"]
    assert {r["entity_id"] for r in journal} == {str(entry.id)}
    assert journal[-1]["operation"] == "INSERT" and journal[0]["operation"] == "UPDATE"
    assert "status" in journal[0]["changed"]
    assert len({x["transaction_id"] for x in lines+journal}) == 1
    assert all(len(e["current_hash"]) == 64 for e in journal)
    assert journal[-1]["previous_hash"] is None
    assert journal[0]["previous_hash"] == journal[1]["current_hash"]
    assert await history(db, c.id, limit=3) == events[:3]
    assert await history(db, c.id, before=events[2]["id"]) == events[3:]
    assert "478.16" not in str(events) and "SYNTHETIC" not in str(events)
    assert u.email not in str(events) and c.name not in str(events)
    assert not await db.scalar(text("SELECT nullif(current_setting('erp.actor_id',true),'')"))


async def test_period_changes_rollback_and_no_op_have_no_false_events(control_db):
    db = control_db
    c, u = await seed_profit_company(db)
    await rights(db, c, u)
    await _open_month(db, c.id, DAY)
    await db.commit()
    cid, uid = c.id, u.id
    before = await history(db, cid, entity="accounting_periods")
    assert len(before) == 1 and before[0]["actor_id"] is None
    await _actor(db, uid)
    await db.execute(text("UPDATE accounting_periods SET is_locked=is_locked WHERE company_id=:c"), {"c": cid})
    assert await history(db, cid, entity="accounting_periods") == before
    await db.execute(text("UPDATE accounting_periods SET status='closed', is_locked=true WHERE company_id=:c"), {"c": cid})
    during = await history(db, cid, entity="accounting_periods")
    assert len(during) == 2 and during[0]["changed"] == ["is_locked", "status"] and during[0]["actor_id"] == uid
    assert during[0]["previous_hash"] == before[0]["current_hash"] != during[0]["current_hash"]
    await db.rollback()
    assert await history(db, cid, entity="accounting_periods") == before


@pytest.mark.parametrize("sql", [
    "UPDATE control_audit SET operation='DELETE' WHERE false",
    "DELETE FROM control_audit WHERE false",
    "TRUNCATE control_audit",
    "INSERT INTO control_audit(entity,operation,changed) VALUES ('forged','VIEW',ARRAY['HTTP 200'])",
    "SELECT erp_audit_scopes('companies','{}'::jsonb)",
])
async def test_history_cannot_be_forged_or_erased(control_db, sql):
    db = control_db
    with pytest.raises(DBAPIError) as err:
        async with db.begin_nested():
            await db.execute(text(sql))
    assert err.value.orig.sqlstate == "42501"


async def test_access_requires_real_scope_actor_and_sanitized_metadata(control_db):
    db = control_db
    c, u = await seed_profit_company(db)
    other, owner = await seed_profit_company(db)
    await rights(db, c, u)
    await rights(db, other, owner)
    await _access(db, c.id, u.id, "VIEW", 200)
    await _actor(db, u.id)
    await _access(db, c.id, owner.id, "VIEW", 200)
    await _access(db, other.id, u.id, "DENIED", 403)
    await _access(db, c.id, u.id, "VIEW", 200, route=ROUTE+"?token=redacted")
    await _access(db, c.id, u.id, "VIEW", 200, ref="private")
    await _access(db, c.id, u.id, "INSERT", 200)
    await _access(db, c.id, u.id, "EXPORT", 403)
    assert not await history(db, c.id, entity=ROUTE)
    assert not await history(db, other.id, entity=ROUTE)
    await _access(db, c.id, u.id, "VIEW", 200, ref=None)
    await _access(db, c.id, u.id, "EXPORT", 200)
    await _access(db, c.id, u.id, "DENIED", 403)
    rows = await history(db, c.id, entity=ROUTE, actor_id=u.id)
    assert [r["operation"] for r in rows] == ["DENIED", "EXPORT", "VIEW"]
    assert [r["entity_id"] for r in rows] == ["17", "17", None]
    assert rows[0]["changed"][0] == "HTTP 403" and all(r["current_hash"] is None for r in rows)
    assert not await history(db, other.id, entity=ROUTE, actor_id=u.id)
    for invalid in (dict(before=-1), dict(actor_id=True), dict(limit=501), dict(entity="")):
        with pytest.raises(ManagementError):
            await history(db, c.id, **invalid)


async def test_migrated_business_tables_have_row_capture(control_db):
    missing = (await control_db.execute(text("""
        SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname='public' AND c.relkind='r'
          AND c.relname NOT IN ('alembic_version','control_audit','fx_company_fences')
          AND c.relname NOT LIKE 'control%fences'
          AND NOT EXISTS (SELECT 1 FROM pg_trigger t WHERE t.tgrelid=c.oid
              AND t.tgfoid='public.erp_control_audit()'::regprocedure
              AND (t.tgtype::integer & 29) = 29 AND t.tgenabled IN ('O','A'))
    """))).scalars().all()
    assert not missing


async def test_real_authenticated_view_export_and_denial_templates(control_db):
    db = control_db
    c, u = await seed_profit_company(db)
    other, _ = await seed_profit_company(db)
    await rights(db, c, u, ("reports.read", "journal_entries.read"))
    await _open_month(db, c.id, DAY)
    await db.commit()
    base = f"https://example.test/api/v1/companies/{c.id}/reports/"
    spec = dict(kind="management", start=DAY.isoformat(), end=DAY.isoformat())
    async with api(db, c, u) as client:
        assert (await client.get(base + "catalog?unused=sensitive")).status_code == 200
        response = await client.post(base + "query", json=spec)
        assert response.status_code == 200
        assert (await client.post(base + "export/csv", json=dict(spec, hash=response.json()["hash"]))).status_code == 200
        assert (await client.post(base + "query", json=dict(spec, kind="cash"))).status_code == 403
        assert (await client.get(f"https://example.test/api/v1/companies/{other.id}/reports/catalog")).status_code == 403
    rows = await history(db, c.id, actor_id=u.id)
    assert [r["operation"] for r in rows] == ["DENIED", "EXPORT", "VIEW", "VIEW"]
    assert rows[1]["entity"] == ROUTE and rows[0]["entity"] == rows[2]["entity"]
    assert all(r["entity"].startswith("/api/v1/companies/{company_id}/reports/") for r in rows)
    assert not await history(db, other.id, actor_id=u.id)
    assert "sensitive" not in str(rows) and u.email not in str(rows)
