"""Product review and company review have separate grants, modes and journals.

Use the same migrated, disposable PostgreSQL fixture and real JWT validation as
the company workflow. All memberships and decisions roll back with the test.
"""
import os
import re
from uuid import uuid4

import pytest
from sqlalchemy import select, text

from app.models.permission import Permission
from app.models.rbac import role_permissions, user_roles
from app.models.role import Role
from app.models.user import User
from app.models.user_company_role import UserCompanyRole
from app.services import payroll_regulatory_mapping_registry as registry
from test_payroll_mapping_review_postgresql import (
    decision, denied, headers, policy, review, state,
)


pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(os.getenv("RUN_POSTGRES_E2E") != "1", reason="Disposable PostgreSQL required"),
]
PRODUCT = "/api/v1/phase13/payroll-mapping-review"
PERIOD = {"income_month": "2026-09", "effective_on": "2026-09-10"}


async def role_id(c, profile):
    result = await c.conn.scalar(select(Role.id).where(Role.name == "p13_review_" + profile))
    assert result is not None, profile
    return result


async def grant(c, uid, profile, *, company=None):
    binding = dict(user_id=uid, role_id=await role_id(c, profile))
    if company is None:
        await c.conn.execute(user_roles.insert().values(**binding))
    else:
        await c.conn.execute(UserCompanyRole.__table__.insert().values(company_id=company, **binding))


async def revoke(c, uid, profile):
    result = await c.conn.execute(user_roles.delete().where(
        user_roles.c.user_id == uid, user_roles.c.role_id == await role_id(c, profile)))
    assert result.rowcount == 1


async def get(c, actor, *, base=PRODUCT, coverage=False, expected=200):
    response = await c.http.get(base + ("/coverage" if coverage else ""),
                                params=PERIOD if coverage else {}, headers=actor)
    assert response.status_code == expected, response.text
    data = response.json()
    if expected == 200:
        assert data["official_generation"] == "BLOCKED"
        assert not registry.APPROVED_MAPPINGS
        if not coverage:
            assert data["scope"] == ("phase13_product" if base == PRODUCT else "company")
            assert data["company_id"] == (None if base == PRODUCT else c.company)
            assert all(e["scope"] == data["scope"] and e["company_id"] == data["company_id"]
                       for e in data["events"])
    return data


async def submit(c, actor, body, expected=200, *, base=PRODUCT):
    route = "/policy" if "mode" in body else "/decisions"
    response = await c.http.post(base + route, headers=actor, json=body)
    assert response.status_code == expected, response.text
    if expected == 200:
        assert response.json()["scope"] == ("phase13_product" if base == PRODUCT else "company")
        assert b"signed_document_base64" not in response.content
    return response.json()


async def test_profile_templates_and_no_implicit_product_access(review):
    c = review
    for name, rights in {
        "manager": {"policy"}, "observer": {"read"},
        "oral": {"read", "oral"}, "written": {"read", "written"},
    }.items():
        names = await c.conn.scalars(select(Permission.name).join(
            role_permissions, Permission.id == role_permissions.c.permission_id
        ).where(role_permissions.c.role_id == await role_id(c, name)))
        assert set(names) == {"mapping_review." + right for right in rights}

    assert (await c.http.get(PRODUCT)).status_code == 401
    company = await get(c, c.clerk, base=c.url)
    assert company["mode"] == "written_only" and company["policy_id"] is None
    for actor in (c.owner, c.clerk, c.outsider):
        await get(c, actor, expected=403)
        await get(c, actor, coverage=True, expected=403)
        await submit(c, actor, policy(None, "written_only"), 403)
        await submit(c, actor, decision(company), 403)

    await grant(c, c.clerk_id, "observer")
    misdirected = await c.http.get(PRODUCT, params={"company_id": c.company}, headers=c.clerk)
    assert misdirected.status_code == 422
    observer = await get(c, c.clerk)
    assert observer["mode"] == "oral_or_written" and observer["policy_id"] is None
    assert observer["can_read"] and not observer["can_record"] and not observer["can_set_policy"]
    assert not observer["can_oral"] and not observer["can_written"]
    assert observer["events"] == []
    await submit(c, c.clerk, policy(None, "written_only"), 403)
    for method in ("oral", "written"):
        await submit(c, c.clerk, decision(observer, method), 403)


async def test_product_mode_retries_revision_and_manager_privacy(review):
    c = review
    await grant(c, c.owner_id, "manager")
    await grant(c, c.clerk_id, "oral")
    first = await get(c, c.clerk)
    assert first["can_oral"] and first["can_read"] and first["can_record"]
    assert not first["can_written"] and not first["can_set_policy"]
    assert first["mode"] == "oral_or_written" and first["policy_id"] is None
    await submit(c, c.clerk, decision(first, "written"), 403)
    await submit(c, c.clerk, decision(first, reviewer_ref=f"user:{c.clerk_id}"), 409)
    await submit(c, c.clerk, decision(first, personal_attestation=False), 422)
    await submit(c, c.owner, decision(first), 403)
    assert (await get(c, c.clerk))["events"] == []
    oral = decision(first)
    await submit(c, c.clerk, dict(oral, company_id=c.company), 422)
    await submit(c, c.clerk, dict(oral, scope="company"), 422)
    accepted = await submit(c, c.clerk, oral)
    assert accepted["kind"] == "oral" and accepted["actor_id"] == c.clerk_id
    assert accepted["policy_id"] is None and accepted["company_id"] is None
    assert (await submit(c, c.clerk, oral))["id"] == accepted["id"]
    await submit(c, c.clerk, dict(oral, decision="reject"), 409)
    manager = await get(c, c.owner)
    assert manager["can_set_policy"] and not manager["can_read"] and not manager["can_record"]
    assert not manager["events"]
    await get(c, c.owner, coverage=True, expected=403)

    change = policy(None, "written_only")
    policy_event = await submit(c, c.owner, change)
    assert (await submit(c, c.owner, change))["id"] == policy_event["id"]
    now = await get(c, c.clerk)
    assert now["policy_id"] == policy_event["id"] and now["mode"] == "written_only"
    assert now["can_oral"] and not now["can_written"]
    await submit(c, c.clerk, decision(first), 409)
    await submit(c, c.clerk, decision(now), 409)
    assert [row["id"] for row in (await get(c, c.owner))["events"]] == [policy_event["id"]]
    restored = await submit(c, c.owner, policy(now["policy_id"]))
    await submit(c, c.clerk, decision(first), 409)
    current = await get(c, c.clerk)
    assert current["mode"] == "oral_or_written"
    assert [row["id"] for row in current["events"]] == [
        restored["id"], policy_event["id"], accepted["id"]]
    assert current["events"][-1]["payload"] == accepted["payload"]
    assert (await get(c, c.clerk, coverage=True))["counts"] == {"approve": 1, "reject": 0, "pending": 204}
    assert (await get(c, c.clerk, base=c.url, coverage=True))["counts"]["pending"] == 205
    assert (await state(c))["events"] == []


async def test_combined_product_grants_revocation_and_scope_specific_history(review):
    c = review
    await grant(c, c.clerk_id, "written")
    first = await get(c, c.clerk)
    assert first["can_written"] and not first["can_oral"]
    await submit(c, c.clerk, decision(first), 403)
    written = decision(first, "written")
    # Identical requests are independent in these two separate journals.
    await submit(c, c.clerk, written, base=c.url)
    saved = await submit(c, c.clerk, written)
    assert saved["kind"] == "written"
    await grant(c, c.clerk_id, "oral")
    combined = await get(c, c.clerk)
    assert combined["can_written"] and combined["can_oral"]
    rejection = decision(first, decision="reject")
    await submit(c, c.clerk, rejection)
    assert (await get(c, c.clerk, coverage=True))["counts"] == {"approve": 0, "reject": 1, "pending": 204}
    assert (await get(c, c.clerk, base=c.url, coverage=True))["counts"]["approve"] == 1

    # Reuse the same JWT after each membership change, including an exact retry.
    await revoke(c, c.clerk_id, "oral")
    await submit(c, c.clerk, rejection, 403)
    await revoke(c, c.clerk_id, "written")
    await get(c, c.clerk, expected=403)
    await submit(c, c.clerk, written, 403)
    await grant(c, c.owner_id, "observer")
    events = (await get(c, c.owner))["events"]
    assert [e["kind"] for e in events] == ["oral", "written"]
    assert [e["kind"] for e in (await state(c))["events"]] == ["written"]


async def test_company_grants_require_both_layers_with_no_product_fallback(review):
    c = review
    broad = await c.conn.scalar(Role.__table__.insert().values(
        name="synthetic-broad-" + uuid4().hex).returning(Role.id))
    for permission in ("employees.manage", "companies.update"):
        pid = await c.conn.scalar(select(Permission.id).where(Permission.name == permission))
        await c.conn.execute(role_permissions.insert().values(role_id=broad, permission_id=pid))

    async def person(label):
        return await c.conn.scalar(User.__table__.insert().values(
            email=uuid4().hex + "@example.test", first_name="Synthetic", last_name=label,
            password_hash="unused").returning(User.id))

    broad_only, granular_only = await person("broad"), await person("granular")
    await c.conn.execute(UserCompanyRole.__table__.insert().values(
        user_id=broad_only, role_id=broad, company_id=c.company))
    for profile in ("manager", "written"):
        await grant(c, granular_only, profile, company=c.company)
        await grant(c, broad_only, profile)
    company = await state(c)
    signed = await submit(c, c.clerk, decision(company, "written"), base=c.url)
    clone = """
        INSERT INTO public.payroll_mapping_review_events
            (company_id, actor_id, request_key, request_fingerprint, kind, mode, policy_id, payload)
        SELECT company_id, :actor, :key, request_fingerprint, kind, mode, policy_id, payload
        FROM public.payroll_mapping_review_events WHERE id = :event
    """
    for user in (broad_only, granular_only):
        await denied(c.conn, clone, dict(actor=user, key=str(uuid4()), event=signed["id"]), codes={"42501"})
        actor = headers(user)
        await get(c, actor, base=c.url, expected=403)
        await get(c, actor, base=c.url, coverage=True, expected=403)
        await submit(c, actor, policy(None), 403, base=c.url)
        await submit(c, actor, decision(company, "written"), 403, base=c.url)
    await get(c, headers(granular_only), expected=403)
    assert (await get(c, headers(broad_only)))["can_written"]
    # A custom method grant without the required read permission is insufficient.
    method = await c.conn.scalar(select(Permission.id).where(Permission.name == "mapping_review.written"))
    await c.conn.execute(role_permissions.insert().values(role_id=broad, permission_id=method))
    await submit(c, headers(broad_only), decision(company, "written"), 403, base=c.url)
    await grant(c, broad_only, "written", company=c.company)
    both = await get(c, headers(broad_only), base=c.url)
    assert both["can_read"] and both["can_written"] and not both["can_set_policy"]
    await submit(c, headers(broad_only), decision(company, "written"), base=c.url)
    await submit(c, headers(broad_only), policy(None), 403, base=c.url)
    assert (await get(c, headers(broad_only)))["events"] == []


async def test_direct_sql_product_role_and_immutable_history_guards(review):
    c = review
    await grant(c, c.owner_id, "written")
    await grant(c, c.clerk_id, "oral")
    oral = await submit(c, c.clerk, decision(await get(c, c.clerk)))
    event = {"event": oral["id"]}
    clone = """
        INSERT INTO public.payroll_product_review_events
            (actor_id, request_key, request_fingerprint, kind, mode, policy_id, payload)
        SELECT :actor, :key, request_fingerprint, kind, mode, policy_id, payload
        FROM public.payroll_product_review_events WHERE id = :event
    """
    for actor in (c.owner_id, c.clerk_id):
        if actor == c.clerk_id:
            await revoke(c, actor, "oral")
        await denied(c.conn, clone, dict(event, actor=actor, key=str(uuid4())), codes={"42501"})
    for sql in (
        "UPDATE public.payroll_product_review_events SET payload = '{}' WHERE id = :event",
        "DELETE FROM public.payroll_product_review_events WHERE id = :event",
    ):
        await denied(c.conn, sql, event, codes={"23514", "42501"})
    await denied(c.conn, "TRUNCATE TABLE public.payroll_product_review_events", {}, codes={"42501"})
    assert (await get(c, c.owner))["events"][0]["payload"] == oral["payload"]


async def _custom_grant(c, uid, company, name):
    """Attach an ordinary permission through a non-review role."""
    pid = await c.conn.scalar(select(Permission.id).where(Permission.name == name))
    if pid is None:
        pid = await c.conn.scalar(Permission.__table__.insert().values(name=name).returning(Permission.id))
    rid = await c.conn.scalar(Role.__table__.insert().values(
        name="ordinary-" + uuid4().hex).returning(Role.id))
    await c.conn.execute(role_permissions.insert().values(role_id=rid, permission_id=pid))
    binding = dict(user_id=uid, role_id=rid)
    if company is None:
        await c.conn.execute(user_roles.insert().values(**binding))
    else:
        await c.conn.execute(UserCompanyRole.__table__.insert().values(company_id=company, **binding))
    return rid


@pytest.mark.parametrize("product", [True, False])
async def test_profile_admin_is_scoped_revision_checked_and_audited(review, product):
    c = review
    company = None if product else c.company
    base = PRODUCT if product else c.url
    opposite = c.url if product else PRODUCT
    target = c.clerk_id
    url = base + "/profiles/" + str(target)
    if product:
        await grant(c, c.owner_id, "manager")
    assert (await c.http.get(url, headers=c.owner)).status_code == 403
    await _custom_grant(c, c.owner_id, company, "users.read")
    await _custom_grant(c, c.owner_id, c.company if product else None, "users.update")
    assert (await c.http.get(url, headers=c.owner)).status_code == 403
    await _custom_grant(c, c.owner_id, company, "users.update")
    assert (await c.http.get(opposite + "/profiles/" + str(target), headers=c.owner)).status_code == 403
    unchanged = await _custom_grant(c, target, company, "users.read")
    first = await c.http.get(url, headers=c.owner)
    assert first.status_code == 200, first.text
    data = first.json()
    assert data["scope"] == ("phase13_product" if product else "company")
    assert data["company_id"] == company and data["user_id"] == target
    assert data["display_name"] and data["profiles"] == []
    assert set(data["eligible"]) == ({"observer", "oral", "written", "manager"} if product else
                                     {"observer", "oral", "written"})
    assert re.fullmatch(r"[a-f0-9]{64}", data["revision"])
    body = dict(profiles=["oral", "written"], reason="Synthetic authorization", expected_revision=data["revision"])
    me = base + "/profiles/" + str(c.owner_id)
    assert (await c.http.get(me, headers=c.owner)).status_code == 403
    assert (await c.http.post(me, headers=c.owner, json=body)).status_code == 403
    assert (await c.http.post(url, headers=c.clerk, json=body)).status_code == 403
    for bad in (dict(profiles=["users.update"]), dict(reason=" ")):
        assert (await c.http.post(url, headers=c.owner, json=dict(body, **bad))).status_code == 422
    if not product:
        rejected = await c.http.post(url, headers=c.owner, json=dict(body, profiles=["manager"]))
        assert rejected.status_code in (403, 409, 422)
    result = await c.http.post(url, headers=c.owner, json=body)
    assert result.status_code == 200, result.text
    granted = result.json()
    assert set(granted["profiles"]) == {"oral", "written"} and granted["revision"] != data["revision"]
    assert (await c.http.get(url, headers=c.owner)).json() == granted
    assert (await get(c, c.clerk, base=base))["can_oral"]
    assert (await c.http.post(url, headers=c.owner, json=dict(body, profiles=[]))).status_code == 409
    current = dict(body, expected_revision=granted["revision"])
    assert (await c.http.post(url, headers=c.owner, json=current)).json() == granted
    removed = await c.http.post(url, headers=c.owner, json=dict(current, profiles=[], reason="Synthetic removal"))
    assert removed.status_code == 200 and removed.json()["profiles"] == []
    if product:
        await get(c, c.clerk, expected=403)
    else:
        # The pre-existing custom grants and all non-review roles survive.
        assert (await state(c))["can_written"]
    roles = user_roles if product else UserCompanyRole.__table__
    query = select(roles.c.role_id).where(roles.c.user_id == target, roles.c.role_id == unchanged)
    if not product:
        query = query.where(roles.c.company_id == company, roles.c.is_active.is_(True))
    assert await c.conn.scalar(query) == unchanged
    log = (await c.conn.execute(text("""
        SELECT * FROM public.payroll_review_profile_changes WHERE target_id=:target ORDER BY id
    """), {"target": target})).mappings().all()
    assert [r["reason"] for r in log] == ["Synthetic authorization", "Synthetic removal"]
    assert all(r["actor_id"] == c.owner_id and r["company_id"] == company and r["created_at"] for r in log)
    assert log[0]["before_profiles"] == log[1]["after_profiles"] == []
    assert set(log[0]["after_profiles"]) == set(log[1]["before_profiles"]) == {"oral", "written"}
    for query in ("DELETE FROM public.payroll_review_profile_changes WHERE id=:event",
                  "UPDATE public.payroll_review_profile_changes SET reason='edited' WHERE id=:event"):
        await denied(c.conn, query, {"event": log[0]["id"]}, codes={"42501", "23514"})


async def test_company_admin_cannot_enroll_nonmembers_or_ineligible_users(review):
    c = review
    for name in ("users.read", "users.update"):
        await _custom_grant(c, c.owner_id, c.company, name)
    target = await c.conn.scalar(User.__table__.insert().values(
        email=uuid4().hex + "@example.test", first_name="Synthetic", last_name="Person",
        password_hash="unused").returning(User.id))
    inactive = await c.conn.scalar(User.__table__.insert().values(
        email=uuid4().hex + "@example.test", first_name="Synthetic", last_name="Inactive",
        password_hash="unused", is_active=False).returning(User.id))
    await _custom_grant(c, inactive, c.company, "employees.manage")
    inactive_url = c.url + "/profiles/" + str(inactive)
    assert (await c.http.get(inactive_url, headers=c.owner)).status_code == 404
    url = c.url + "/profiles/" + str(target)
    assert (await c.http.get(url, headers=c.owner)).status_code == 404
    await _custom_grant(c, target, c.company, "companies.update")
    actual = (await c.http.get(url, headers=c.owner)).json()
    assert actual["eligible"] == ["manager"]
    for field in ("oral", "written", "observer"):
        body = dict(profiles=[field], reason="Test eligibility", expected_revision=actual["revision"])
        assert (await c.http.post(url, headers=c.owner, json=body)).status_code in (403, 409, 422)
    assert (await c.http.get(url, headers=c.owner)).json() == actual


async def test_general_company_role_routes_cannot_grant_review_profiles(review):
    c = review
    for name in ("users.create", "users.update"):
        await _custom_grant(c, c.owner_id, c.company, name)
    email = "test-" + uuid4().hex + "@example.com"
    target = await c.conn.scalar(User.__table__.insert().values(
        email=email, first_name="Synthetic", last_name="Worker",
        password_hash="unused").returning(User.id))
    base = f"/api/v1/companies/{c.company}/users"
    for role in ("p13_review_manager", "p13_review_oral"):
        add = await c.http.post(base + "/", headers=c.owner, json={"role": role, "email": email})
        assert add.status_code == 403, add.text
        replace = await c.http.patch(base + f"/{target}/role", headers=c.owner, json={"role": role})
        assert replace.status_code == 403, replace.text
    await get(c, headers(target), base=c.url, expected=403)
