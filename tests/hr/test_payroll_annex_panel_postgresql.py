"""Draft chooser with active company permissions and synthetic native sources."""
import os
from unittest.mock import patch

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.database import get_db
from app.main import app
from app.models.company import Company
from app.models.user import User
from test_payroll_annex_api_postgresql import account
from test_payroll_annex_personnel_check_postgresql import _d1, _d5, _d6, personnel_engine
from test_payroll_annex_retention_postgresql import (
    employee_engine, tax_engine, psp_engine, artifact_engine, annex_engine, count,
)
from test_payroll_regulatory_hr_snapshot_store_postgresql import create_report


pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_E2E") != "1", reason="Disposable PostgreSQL required")]


@pytest.mark.parametrize("kind", ["d1", "d5", "d6"])
async def test_draft_list_never_crosses_company_scope(annex_engine, personnel_engine, kind):
    assert annex_engine is personnel_engine
    sessions = async_sessionmaker(annex_engine, expire_on_commit=False)
    async with sessions() as db:
        source = await {"d1": _d1, "d5": _d5, "d6": _d6}[kind](db)
        cid = source.company_id
        draft = await create_report(db, await db.get(Company, cid), await db.get(User, source.created_by),
                                    source, kind, 2)
        another = Company(name="Another synthetic employer")
        db.add(another)
        await db.flush()
        _, writer = await account(db, "employees.manage", {cid: True})
        _, reader = await account(db, "employees.read", {cid: True})
        _, other = await account(db, "employees.manage", {another.id: True, cid: False})
        await db.commit()

    async def session():
        async with sessions() as db:
            yield db

    base = f"/api/v1/companies/{cid}/payroll-annexes/drafts"
    query = dict(kind=kind, month="2026-09")
    with patch.dict(app.dependency_overrides, {get_db: session}, clear=True):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as api:
            for denied in (reader, other):
                assert (await api.get(base, params=query, headers=denied)).status_code == 403
            foreign = f"/api/v1/companies/{another.id}/payroll-annexes/drafts"
            assert (await api.get(foreign, params=query, headers=other)).status_code == 404
            for change, code in ((dict(month="2026-13"), 422), (dict(month="2027-01"), 404),
                                 (dict(kind="4df"), 422)):
                response = await api.get(base, params=dict(query, **change), headers=writer)
                assert response.status_code == code
            result = await api.get(base, params=query, headers=writer)
            assert result.status_code == 200 and result.headers["cache-control"] == "no-store"
            assert result.json() == dict(company_id=cid, period_id=source.payroll_period_id,
                kind=kind, month="2026-09", official_generation="BLOCKED", drafts=[
                    dict(id=draft.id, revision=2, has_rows=False, has_source=False, archived=False),
                    dict(id=source.id, revision=1, has_rows=kind == "d1", has_source=True, archived=False),
                ])
            async with sessions() as db:
                assert await count(db) == 0
