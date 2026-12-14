"""Only synthetic companies, a disposable local cluster and the actual permission tables."""
import pytest
from sqlalchemy import select

from app.models.company import Company
from app.models.role import Role
from app.models.user_company_role import UserCompanyRole
from desk_fixtures import (_profit_runtime, _management_runtime, _treasury_runtime, _fx_runtime,
                           _reports_runtime, _control_runtime, _exchange_runtime, _desk_runtime, desk_db)
from test_exchange_postgresql import seed_exchange
from test_profit_tax_postgresql import api, rights


pytestmark = pytest.mark.asyncio
BASE = "https://example.test/api/v1/"


async def test_discovery_is_not_authorization(desk_db):
    db = desk_db
    company, user = await seed_exchange(db, grants={"counterparties.read"})
    other = Company(name="Чуже підприємство")
    db.add(other)
    await db.flush()
    await rights(db, other, user, {"users.create", "companies.update"}, linked=False)
    await rights(db, company, user, {"users.create"}, linked=False, active=False)
    await db.commit()
    url = f"{BASE}companies/{company.id}/"
    async with api(db, company, user) as client:
        response = await client.get(url+"desk")
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        info = response.json()
        assert info["permissions"] == ["counterparties.read"] and not info["assignable"]
        assert info["company_id"] == company.id and len(info["roles"]) == 1
        assert (await client.get(BASE+"desk/access")).json() == {"can_create_company": False}
        assert (await client.get(f"{BASE}companies/{other.id}/desk")).status_code == 404
        assert (await client.get(url+"users/")).status_code == 403
        assert (await client.post(url+"counterparties",json={"name":"Тест", "counterparty_type":"both"})).status_code == 403
    async with api(db, company, None) as client:
        for path in (url+"desk", BASE+"desk/access"):
            assert (await client.get(path)).status_code == 401


async def test_change_in_role_takes_effect(desk_db):
    db = desk_db
    company, user = await seed_exchange(db, grants={"users.create","users.read","companies.create"})
    role = await db.scalar(select(UserCompanyRole).where(UserCompanyRole.user_id == user.id))
    assert role
    if not await db.scalar(select(Role).where(Role.name=="seller")):
        db.add(Role(name="seller"))
    await db.commit()
    url = f"{BASE}companies/{company.id}/desk"
    async with api(db,company,user) as client:
        info = (await client.get(url)).json()
        assert "seller" in info["assignable"]
        assert all(not name.startswith(("p13_review_", "profit_")) for name in info["assignable"])
        # A company role never grants a global permission.
        assert (await client.get(BASE+"desk/access")).json() == {"can_create_company":False}
        role.is_active = False
        await db.commit()
        info = (await client.get(url)).json()
        assert not any(info[k] for k in ("assignable","roles","permissions"))
        company.is_active = False
        await db.commit()
        assert (await client.get(url)).status_code == 404
        assert (await client.get(f"{BASE}companies/99999999999/desk")).status_code == 404


async def test_global_company_setup_and_assignment(desk_db):
    from app.models.rbac import user_roles
    from app.models.account import Account
    from app.models.user import User
    from app.models.user_company import user_companies

    db = desk_db
    original, user = await seed_exchange(db, grants={"companies.create", "users.create", "users.read"})
    role_id = await db.scalar(select(UserCompanyRole.role_id).where(UserCompanyRole.user_id == user.id))
    for role in ("seller", "admin", "p13_review_oral"):
        if not await db.scalar(select(Role).where(Role.name == role)):
            db.add(Role(name=role))
    colleague = User(email="colleague22@example.com", first_name="Тест", last_name="Тест",
                     is_active=True, password_hash="NO_LOGIN")
    db.add(colleague)
    await db.commit()
    body = {"name":"Синтетичне підприємство", "edrpou":"00812001", "salary_payment_day":4,
            "inventory_valuation_method":"fifo", "chart_of_accounts_template":"general_291"}
    async with api(db, original, user) as client:
        assert (await client.post(BASE+"companies/",json=body)).status_code == 403
        await db.execute(user_roles.insert().values(role_id=role_id,user_id=user.id))
        await db.commit()
        assert (await client.get(BASE+"desk/access")).json() == {"can_create_company":True}
        saved = await client.post(BASE+"companies/",json=body)
        assert saved.status_code==201,saved.text[:160]
        assert saved.json()["salary_payment_day"]==4
        company = saved.json()["id"]
        assert await db.scalar(select(Account.id).where(Account.company_id==company))
        assert (await client.get(f"{BASE}companies/{company}/desk")).json()["roles"]==["admin"]
        assert (await client.post(BASE+"companies/",json=body)).status_code == 409
        users = f"{BASE}companies/{original.id}/users/"
        for role, status in (("p13_review_oral",403),("seller",201),("seller",201)):
            result = await client.post(users, json={"role":role,"email":colleague.email})
            assert result.status_code==status,result.text[:100]
        assert result.json()["roles"]==["seller"]
        memberships = await db.scalars(select(user_companies.c.company_id).where(
            user_companies.c.user_id==colleague.id))
        assert list(memberships)==[original.id]
        assert not await db.scalar(select(user_roles.c.role_id).where(user_roles.c.user_id==colleague.id))
