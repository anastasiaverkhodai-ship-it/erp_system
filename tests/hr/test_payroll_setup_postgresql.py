"""Standard company onboarding through the real routes in a disposable schema."""
from base64 import b64encode
from contextlib import asynccontextmanager
import os
from unittest.mock import patch

from httpx import ASGITransport, AsyncClient
import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.database import get_db
from app.core.security import hash_password
from app.main import app
from app.models.company import Company
from app.models.employee import Employee
from app.models.payroll_psp import PayrollPSPDocument
from app.models.permission import Permission
from app.models.rbac import role_permissions, user_roles
from app.models.role import Role
from app.models.user import User
from app.models.user_company_role import UserCompanyRole
from test_payroll_annex_api_postgresql import account
from test_payroll_psp_claims_postgresql import employee_engine, tax_engine, psp_engine


pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_E2E") != "1", reason="Disposable PostgreSQL required")]


@pytest_asyncio.fixture
async def setup_portal(psp_engine):
    sessions = async_sessionmaker(psp_engine, expire_on_commit=False)
    async with sessions() as db:
        main, other, closed = Company(name="A Приклад"), Company(name="B Інше"), Company(name="C Архів", is_active=False)
        db.add_all([main, other, closed])
        await db.flush()
        user, writer = await account(db, "employees.read", {main.id: True, other.id: True, closed.id: True})
        _, reader = await account(db, "employees.read", {main.id: True})
        _, inactive = await account(db, "employees.read", {main.id: False})
        actor = await db.get(User, user)
        actor.email, actor.password_hash = "synthetic@example.com", hash_password("synthetic")
        role = Role(name="admin")
        db.add(role)
        await db.flush()
        for code in ("employees.manage", "companies.update", "companies.create", "employees.read", "mapping_review.policy"):
            perm = await db.scalar(select(Permission).where(Permission.name == code))
            if perm is None:
                perm = Permission(name=code)
                db.add(perm)
                await db.flush()
            await db.execute(role_permissions.insert().values(role_id=role.id, permission_id=perm.id))
        # A review reader without employees.manage never sees decisions.
        read = await db.scalar(select(Permission).where(Permission.name == "mapping_review.read"))
        if read is None:
            read = Permission(name="mapping_review.read")
            db.add(read)
        limited = Role(name="decision-reader")
        db.add(limited)
        await db.flush()
        await db.execute(role_permissions.insert().values(role_id=limited.id, permission_id=read.id))
        db.add(UserCompanyRole(user_id=user, role_id=limited.id, company_id=other.id, is_active=True))
        await db.execute(user_roles.insert().values(user_id=user, role_id=role.id))
        db.add(UserCompanyRole(user_id=user, role_id=role.id, company_id=main.id, is_active=True))
        await db.commit()

    async def session():
        async with sessions() as db:
            yield db

    with patch.dict(app.dependency_overrides, {get_db: session}, clear=True):
        yield sessions, writer, reader, inactive, main.id, other.id, closed.id


@asynccontextmanager
async def client(headers):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://test/api/v1/", headers=headers) as api:
        yield api


async def test_setup_permissions_and_membership_are_company_scoped(setup_portal):
    _, writer, reader, inactive, cid, other, closed = setup_portal
    async with client({}) as api:
        assert (await api.get("payroll-setup/access")).status_code == 401
        result = await api.get("payroll-setup/panel")
        assert result.status_code == 200 and result.headers["cache-control"] == "no-store"
        assert "A Приклад" not in result.text
    async with client(writer) as api:
        rights = (await api.get("payroll-setup/access")).json()
        assert rights["can_create"] is True
        assert rights["permissions"][str(other)] == ["employees.read"]
        assert str(closed) not in rights["permissions"]
        assert {"companies.update", "employees.read", "employees.manage",
                "mapping_review.policy"} == set(rights["permissions"][str(cid)])
        assert (await api.get(f"payroll-setup/companies/{closed}/employees/1/records")).status_code == 403
        assert (await api.patch(f"companies/{other}", json={"name":"Test"})).status_code == 403
    async with client(reader) as api:
        assert (await api.get("payroll-setup/access")).json() == {
            "can_create": False, "permissions": {str(cid): ["employees.read"]}}
        assert (await api.post("companies/", json={"name":"Test"})).status_code == 403
        assert (await api.post(f"companies/{cid}/employees", json={})).status_code == 403
    async with client(inactive) as api:
        assert (await api.get("payroll-setup/access")).json()["permissions"] == {}
        assert (await api.get(f"payroll-setup/companies/{cid}/employees/1/records")).status_code == 403


async def test_document_metadata_roundtrip_and_rejection(setup_portal):
    sessions, writer, _, _, cid, other, _ = setup_portal
    root = f"companies/{cid}"
    person = dict(employee_number="A-004", first_name="Тест", last_name="Приклад", hire_date="2026-09-01")
    async with client(writer) as api:
        assert (await api.patch(root, json={"edrpou":"00012345", "salary_payment_day":5})).status_code == 200
        assert (await api.patch(root, json={"salary_payment_day":9})).status_code == 422
        assert (await api.post(root + "/employees", json=dict(person, payment_iban="UA12"))).status_code == 422
        employee = await api.post(root + "/employees", json=person)
        assert employee.status_code == 201
        pid = employee.json()["id"]
        assert (await api.post(root + "/employees", json=person)).status_code == 409
        target = f"{root}/payroll-psp/employees/{pid}/documents"
        doc = dict(request_key="setup-1", document_kind="application", issued_on="2026-09-01",
                   received_on="2026-09-02", internal_registration_id="PSP-1",
                   source_kind="uploaded_copy", content_media_type="text/plain")
        assert (await api.post(target, json={"data":doc})).status_code == 409
        raw = b"SYNTHETIC PRIVATE COPY"
        upload = dict(data=doc,content_base64=b64encode(raw).decode())
        first = await api.post(target, json=upload)
        assert first.status_code == 201
        assert (await api.post(target, json=upload)).json()["id"] == first.json()["id"]
        assert (await api.post(target, json=dict(upload,content_base64="Yg=="))).status_code == 409
        facts = dict(employee_id=pid,case_start="2026-09-11",issued_on="2026-09-11",document_reference="PRIVATE reference",
                     total_service_months=25, service_days=1, recent_service_months="10",request_key="setup-2")
        assert (await api.post(root + "/payroll-insurance-evidence", json=facts)).status_code == 201
        assert (await api.post(root + "/payroll-insurance-evidence", json=dict(facts,service_days=4))).status_code == 409
        records = await api.get(f"payroll-setup/{root}/employees/{pid}/records")
        assert records.status_code == 200 and records.headers["cache-control"] == "no-store"
        assert len(records.json()["documents"]) == len(records.json()["insurance"]) == 1
        assert records.json()["insurance"][0]["status"] == "pending"
        assert "PRIVATE" not in records.text and upload["content_base64"] not in records.text
        assert (await api.get(f"payroll-setup/companies/{other}/employees/{pid}/records")).status_code == 404
    async with sessions() as db:
        assert await db.scalar(text(
            "SELECT count(*) FROM control_audit WHERE company_id = :cid AND operation = 'VIEW' "
            "AND entity LIKE '%/records' AND entity_id = :pid AND actor_id IS NOT NULL"
        ), {"cid": cid, "pid": str(pid)}) == 1
        assert (await db.get(Company, cid)).salary_payment_day == 5
        assert (await db.get(Employee, pid)).employee_number == "A-004"
        assert (await db.get(PayrollPSPDocument, first.json()["id"])).content_bytes == raw
