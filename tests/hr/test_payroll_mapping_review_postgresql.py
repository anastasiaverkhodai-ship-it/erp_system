"""Authenticated review workflow on a migrated, disposable PostgreSQL database.

Only the connection dependency is replaced. Each HTTP request gets a fresh
session and can commit a savepoint. All synthetic records stay in one outer
transaction, rolled back at teardown, including direct SQL guard probes.
"""
from base64 import b64encode
from datetime import datetime
from hashlib import sha256
import os
import re
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4
from zoneinfo import ZoneInfo

from httpx import ASGITransport, AsyncClient
import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import engine, get_db
from app.core.security import create_access_token
from app.main import app
from app.models.company import Company
from app.models.permission import Permission
from app.models.rbac import role_permissions
from app.models.role import Role
from app.models.user import User
from app.models.user_company_role import UserCompanyRole
from app.services import payroll_regulatory_mapping_registry as registry


pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(os.getenv("RUN_POSTGRES_E2E") != "1", reason="Disposable PostgreSQL required"),
]
BASE = "/api/v1/companies/{}/payroll-mapping-review"
SYNTHETIC_BYTES = b"TEST-ONLY checksum input, no human signature"


def headers(uid):
    return {"Authorization": "Bearer " + create_access_token(uid)}


async def seed(db):
    org, other = (Company(name="Synthetic mapping " + uuid4().hex) for _ in range(2))
    db.add_all([org, other])
    people = [
        User(email=uuid4().hex + "@example.test", first_name="Synthetic",
             last_name=label, password_hash="unused")
        for label in ("owner", "clerk", "outsider")
    ]
    db.add_all(people)
    await db.flush()
    owner, clerk, outsider = people
    for permission_name, member in (
        ("companies.update", owner), ("employees.manage", clerk),
        ("mapping_review.policy", owner), ("mapping_review.read", clerk),
        ("mapping_review.oral", clerk), ("mapping_review.written", clerk),
    ):
        permission = await db.scalar(select(Permission).filter_by(name=permission_name))
        if permission is None:
            permission = Permission(name=permission_name)
            db.add(permission)
        role = Role(name="mapping-fixture-" + uuid4().hex)
        db.add(role)
        await db.flush()
        await db.execute(role_permissions.insert().values(role_id=role.id, permission_id=permission.id))
        for user, company, active in ((member, org, True), (outsider, org, False), (outsider, other, True)):
            db.add(UserCompanyRole(user_id=user.id, company_id=company.id, role_id=role.id, is_active=active))
    await db.commit()
    return SimpleNamespace(
        url=BASE.format(org.id), other_url=BASE.format(other.id), company=org.id,
        owner_id=owner.id, clerk_id=clerk.id, owner=headers(owner.id),
        clerk=headers(clerk.id), outsider=headers(outsider.id),
    )


@pytest_asyncio.fixture
async def review():
    url = engine.url
    host = url.query.get("host", url.host)
    assert (url.username == "erp_user"
            and re.fullmatch("erp_r3_copy_[0-9a-f]{16}", url.database or "")
            and isinstance(host, str)
            and (host in ("127.0.0.1", "localhost", "::1") or host.startswith("/")))
    async with engine.connect() as conn:
        outer = await conn.begin()

        def session():
            return AsyncSession(conn, join_transaction_mode="create_savepoint", expire_on_commit=False)

        async def db_for_request():
            async with session() as db:
                yield db

        try:
            assert (await conn.execute(text("SELECT current_database(), current_user"))).one() == (
                url.database, "erp_user")
            async with session() as db:
                ctx = await seed(db)
            ctx.conn = conn
            with patch.dict(app.dependency_overrides, {get_db: db_for_request}, clear=True):
                async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ctx.http:
                    yield ctx
        finally:
            await outer.rollback()


async def state(ctx, other=False):
    response = await ctx.http.get(
        ctx.other_url if other else ctx.url, headers=ctx.outsider if other else ctx.clerk
    )
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["official_generation"] == "BLOCKED"
    assert not registry.APPROVED_MAPPINGS
    return data


def policy(policy_id, mode="oral_or_written"):
    return dict(request_key=str(uuid4()), expected_policy_id=policy_id, mode=mode,
                reason="Synthetic policy for an isolated test")


def decision(snapshot, method="oral", **changes):
    body = dict(
        request_key=str(uuid4()), expected_policy_id=snapshot["policy_id"], method=method,
        manifest_sha256=snapshot["manifest_sha256"], reviewed_commit=snapshot["reviewed_commit"],
        reviewer_name="Synthetic Reviewer", reviewer_ref="fixture-independent-reviewer",
        role="Test accountant", competence_ref="fixture-competence", authority_ref="fixture-authority",
        independence_confirmed=True, review_date=datetime.now(ZoneInfo("Europe/Kyiv")).date().isoformat(),
        income_months=["2026-09"], decision="approve", personal_attestation=True,
        field_ids=[snapshot["fields"][0]["review_id"]], reason="Test scope only",
        applicable_from="2026-07-17", applicable_through=None, signed_decision_sha256=None,
    )
    if method == "written":
        body.update(signed_document_base64=b64encode(SYNTHETIC_BYTES).decode(),
                    signed_decision_sha256=sha256(SYNTHETIC_BYTES).hexdigest())
    return dict(body, **changes)


async def post(ctx, body, expected=200, *, setting=False):
    response = await ctx.http.post(
        ctx.url + ("/policy" if setting else "/decisions"),
        headers=ctx.owner if setting else ctx.clerk, json=body,
    )
    assert response.status_code in ((expected,) if isinstance(expected, int) else expected), response.text
    assert b64encode(SYNTHETIC_BYTES) not in response.content
    return response.json()


async def enable(ctx):
    request = policy(None)
    event = await post(ctx, request, setting=True)
    assert event["kind"] == "policy" and event["actor_id"] == ctx.owner_id
    assert (await post(ctx, request, setting=True))["id"] == event["id"]
    await post(ctx, dict(request, reason="Conflict in same policy request"), 409, setting=True)
    snapshot = await state(ctx)
    assert snapshot["policy_id"] == event["id"] and snapshot["mode"] == "oral_or_written"
    return snapshot


async def test_real_jwt_company_permissions_and_inactive_membership(review):
    c = review
    assert (await c.http.get(c.url)).status_code == 401
    assert (await c.http.get(c.url, headers=c.outsider)).status_code == 403
    assert (await c.http.get(c.other_url, headers=c.owner)).status_code == 403
    first = await state(c)
    assert first["policy_id"] is None and first["mode"] == "written_only"
    assert not first["can_set_policy"] and first["can_record"]
    owner = (await c.http.get(c.url, headers=c.owner)).json()
    assert owner["can_set_policy"] and not owner["can_record"]
    for actor in (c.clerk, c.outsider):
        response = await c.http.post(c.url + "/policy", headers=actor, json=policy(None))
        assert response.status_code == 403
    for actor in (c.owner, c.outsider):
        response = await c.http.post(c.url + "/decisions", headers=actor, json=decision(first, "written"))
        assert response.status_code == 403
    assert (await state(c))["events"] == []
    assert (await state(c, other=True))["events"] == []


async def test_policy_restore_keeps_both_methods_and_prevents_stale_oral_writes(review):
    c = review
    first = await state(c)
    assert len({row["review_id"] for row in first["fields"]}) == 205
    await post(c, decision(first), 409)
    written = decision(first, "written")
    signed = await post(c, written)
    assert signed["kind"] == "written" and signed["actor_id"] == c.clerk_id
    assert signed["payload"]["signed_decision_sha256"] == sha256(SYNTHETIC_BYTES).hexdigest()
    both = await enable(c)
    await post(c, decision(first), 409)
    scope = [f["review_id"] for f in both["fields"][1:3]]
    oral = decision(both, field_ids=scope)
    accepted = await post(c, oral)
    assert accepted["kind"] == "oral" and accepted["actor_id"] == c.clerk_id
    assert accepted["policy_id"] == both["policy_id"]
    assert accepted["payload"]["signed_decision_sha256"] is None
    assert set(accepted["payload"]["field_ids"]) == set(scope)
    assert (await post(c, oral))["id"] == accepted["id"]
    await post(c, dict(oral, decision="reject"), 409)
    rejection = await post(c, decision(both, "written", decision="reject"))
    assert rejection["payload"]["decision"] == "reject"
    await post(c, policy(None, "written_only"), 409, setting=True)
    restore = await post(c, policy(both["policy_id"], "written_only"), setting=True)
    now = await state(c)
    assert now["policy_id"] == restore["id"] and now["mode"] == "written_only"
    await post(c, decision(both), 409)
    await post(c, decision(now), 409)
    assert len(now["events"]) == 5
    past = {e["id"]: e for e in now["events"]}
    assert past[accepted["id"]]["payload"] == accepted["payload"]
    assert past[signed["id"]]["payload"] == signed["payload"]
    assert all("signed_document_base64" not in row["payload"] for row in past.values())
    assert (await state(c))["events"] == now["events"]
    assert (await state(c, other=True))["events"] == []
    assert (await state(c, other=True))["mode"] == "written_only"


async def test_invalid_claims_and_missing_written_bytes_leave_no_decisions(review):
    c = review
    snapshot = await enable(c)
    oral = decision(snapshot)
    written = decision(snapshot, "written")
    for changes in (
        {"field_ids": []}, {"field_ids": ["PAYROLL_SOURCE"]}, {"field_ids": oral["field_ids"] * 2},
        {"field_ids": ["d1:header:NONEXISTENT"]}, {"independence_confirmed": False},
        {"personal_attestation": False}, {"reviewer_ref": "  "}, {"income_months": ["2026-13"]},
        {"manifest_sha256": "0"*64}, {"reviewed_commit": "0"*40}, {"review_date": "2999-01-01"},
        {"signed_decision_sha256": written["signed_decision_sha256"]},
        {"actor_id": c.owner_id},
    ):
        await post(c, dict(oral, **changes), (422, 409))
    await post(c, dict(written, signed_decision_sha256="0"*64), (422, 409))
    del written["signed_document_base64"]
    await post(c, written, (422, 409))
    assert (await state(c))["events"] == snapshot["events"]


async def denied(conn, sql, params, *, codes):
    with pytest.raises(DBAPIError) as error:
        async with conn.begin_nested():
            await conn.execute(text(sql), params)
    assert error.value.orig.sqlstate in codes


async def test_direct_sql_cannot_overwrite_history_or_bypass_active_policy(review):
    c = review
    both = await enable(c)
    row = await post(c, decision(both))
    conn = c.conn
    target = {"event_id": row["id"]}
    for command in (
        "UPDATE public.payroll_mapping_review_events SET payload = '{}' WHERE id = :event_id",
        "DELETE FROM public.payroll_mapping_review_events WHERE id = :event_id",
    ):
        await denied(conn, command, target, codes={"23514", "42501"})
    assert not await conn.scalar(text(
        "SELECT has_table_privilege(current_user, 'public.payroll_mapping_review_events', 'TRUNCATE')"))
    # This statement runs only as the non-owner inside the rolled-back disposable fixture.
    await denied(conn, "TRUNCATE TABLE public.payroll_mapping_review_events", {}, codes={"42501"})
    clone = """
        INSERT INTO public.payroll_mapping_review_events
            (company_id, actor_id, request_key, request_fingerprint, kind, mode, policy_id, payload)
        SELECT company_id, :actor, :new_key, request_fingerprint, kind, mode, policy_id,
               payload || CAST(:extra AS jsonb)
        FROM public.payroll_mapping_review_events WHERE id = :event_id
    """

    def params(actor, extra="{}"):
        return dict(target, actor=actor, new_key=str(uuid4()), extra=extra)

    await denied(conn, clone, params(c.owner_id), codes={"42501"})
    await denied(conn, clone, params(c.clerk_id, '{"personal_attestation":false}'), codes={"23514"})
    await post(c, policy(both["policy_id"], "written_only"), setting=True)
    await denied(conn, clone, params(c.clerk_id), codes={"23514"})
    saved = (await conn.execute(text(
        "SELECT actor_id, payload FROM public.payroll_mapping_review_events WHERE id = :event_id"),
        target)).one()
    assert saved.actor_id == c.clerk_id
    assert saved.payload == row["payload"]
    assert len((await state(c))["events"]) == 3


async def test_explicit_205_field_scope_and_later_rejection_are_separate_events(review):
    c = review
    both = await enable(c)
    keys = sorted(item["review_id"] for item in both["fields"])
    body = decision(both, field_ids=keys, income_months=["2026-08", "2026-09"])
    abroad = await c.http.post(c.other_url + "/decisions", headers=c.outsider, json=body)
    assert abroad.status_code == 409
    assert (await state(c, other=True))["events"] == []
    recorded = await post(c, body)
    assert sorted(recorded["payload"]["field_ids"]) == keys
    assert len(keys) == 205 and recorded["kind"] == "oral"
    assert recorded["payload"]["income_months"] == body["income_months"]
    reject = await post(c, decision(both, field_ids=keys[-1:], decision="reject"))
    current = await state(c)
    assert [row["id"] for row in current["events"]] == [
        reject["id"], recorded["id"], both["policy_id"]]
    history = await c.http.get(c.url, headers=c.clerk, params={"before_id": reject["id"]})
    assert history.status_code == 200
    older = history.json()["events"]
    assert older[0]["id"] == recorded["id"] and older[0]["payload"] == recorded["payload"]
    assert all(row["id"] < reject["id"] for row in older)
    # A company can re-enable oral review, but stale browser forms still refer to the old policy.
    restore = await post(c, policy(both["policy_id"], "written_only"), setting=True)
    again = await post(c, policy(restore["id"]), setting=True)
    assert again["id"] != both["policy_id"]
    await post(c, decision(both), 409)
    after = await state(c)
    assert len(after["events"]) == 5
    assert [row["payload"]["decision"] for row in after["events"] if row["kind"] == "oral"] == [
        "reject", "approve"]


async def test_current_coverage_uses_latest_effective_decision_per_company_month_and_field(review):
    c = review
    both = await enable(c)
    keys = [field["review_id"] for field in both["fields"][:2]]
    original = await post(c, decision(
        both, field_ids=keys, applicable_from="2026-09-07", applicable_through="2026-09-30"))
    replacement = await post(c, decision(
        both, "written", decision="reject", field_ids=keys[:1],
        applicable_from="2026-09-10", applicable_through="2026-09-10"))
    await post(c, policy(both["policy_id"], "written_only"), setting=True)
    params = {"income_month": "2026-09", "effective_on": "2026-09-10"}
    path = c.url + "/coverage"
    assert (await c.http.get(path, headers=c.outsider, params=params)).status_code == 403

    async def coverage(actor, url, counts, **filters):
        response = await c.http.get(url, headers=actor, params=dict(params, **filters))
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["official_generation"] == "BLOCKED"
        assert result["counts"] == dict(zip(("approve", "reject", "pending"), counts, strict=True))
        fields = {r["review_id"]: r for r in result["fields"]}
        assert len(fields) == len(result["fields"]) == 205
        pending = [r for r in fields.values() if r["decision"] == "pending"]
        assert len(pending) == counts[2]
        assert all(r["event_id"] is None and r["method"] is None for r in pending)
        return fields

    current = await coverage(c.clerk, path, (1, 1, 203))
    assert current[keys[0]]["decision"] == "reject"
    assert current[keys[0]]["event_id"] == replacement["id"]
    assert current[keys[0]]["method"] == "written"
    assert current[keys[1]]["decision"] == "approve"
    assert current[keys[1]]["event_id"] == original["id"]
    assert current[keys[1]]["method"] == "oral"
    # Check both inclusive endpoints and the days immediately outside the accepted interval.
    for day in ("2026-09-07", "2026-09-30"):
        earlier = await coverage(c.clerk, path, (2, 0, 203), effective_on=day)
        assert all(earlier[key]["event_id"] == original["id"] for key in keys)
    for day in ("2026-09-06", "2026-10-01"):
        await coverage(c.clerk, path, (0, 0, 205), effective_on=day)
    await coverage(c.clerk, path, (0, 0, 205), income_month="2026-08")
    await coverage(c.outsider, c.other_url + "/coverage", (0, 0, 205))
    assert not registry.APPROVED_MAPPINGS


async def test_v11_coverage_checks_form_date_separately_from_historical_income_and_rule(review):
    c = review
    both = await enable(c)
    assert both["form_effective_from"] == "2026-07-17"
    field = "4df:section_ii:R0207G03A"
    scope = dict(income_months=["2020-06"], field_ids=[field], applicable_from="2020-01-01")
    original = await post(c, decision(both, **scope))
    assert original["payload"]["applicable_from"] == "2020-01-01"

    async def check(day, expected, event=None, month="2020-06"):
        response = await c.http.get(c.url + "/coverage", headers=c.clerk,
                                    params={"income_month": month, "effective_on": day})
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["form_effective_from"] == both["form_effective_from"]
        assert result["form_applicable"] is (day >= "2026-07-17")
        assert result["income_month"] == month and result["effective_on"] == day
        assert result["official_generation"] == "BLOCKED" and not result["registry_updated"]
        assert result["counts"] == {
            "approve": int(expected == "approve"), "reject": int(expected == "reject"),
            "pending": 205 if event is None else 204,
        }
        row, = [r for r in result["fields"] if r["review_id"] == field]
        assert row["decision"] == expected
        assert row["event_id"] == (event["id"] if event else None)
        assert row["method"] == (event["kind"] if event else None)

    await check("2026-07-16", "pending")
    await check("2026-07-17", "approve", original)
    await check("2026-07-17", "pending", month="2020-09")
    objection = await post(c, decision(both, "written", decision="reject", **scope))
    await check("2026-07-16", "pending")
    await check("2026-07-17", "reject", objection)
    corrected = await post(c, decision(both, **dict(scope, applicable_from="2026-07-18")))
    await check("2026-07-17", "reject", objection)
    await check("2026-07-18", "approve", corrected)
    assert [row["id"] for row in (await state(c))["events"]] == [
        corrected["id"], objection["id"], original["id"], both["policy_id"]]
