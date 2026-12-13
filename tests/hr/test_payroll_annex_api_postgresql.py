"""Real JWT and ASGI requests for confidential, internal-only annex evidence.

Only the connection dependency changes. Each request uses a fresh session in
the disposable fixture schema. No role, authentication or renderer mocks.
"""
from base64 import b64decode, b64encode
from copy import deepcopy
from hashlib import sha256
import json
import os
from unittest.mock import patch
from uuid import uuid4

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.database import get_db
from app.core.security import create_access_token
from app.main import app
from app.models.company import Company
from app.models.payroll_annex_archive import PayrollAnnexArchive
from app.models.permission import Permission
from app.models.rbac import role_permissions
from app.models.role import Role
from app.models.user import User
from app.models.user_company import user_companies
from app.models.user_company_role import UserCompanyRole
from test_payroll_annex_personnel_check_postgresql import (
    _archive, _d5, personnel_engine, reconcile_saved_personnel,
)
from test_payroll_annex_retention_postgresql import (
    employee_engine, tax_engine, psp_engine, artifact_engine, annex_engine, count, prepare, still_draft,
)


pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_E2E") != "1", reason="Disposable PostgreSQL required")]


async def account(db, permission, companies, *, active=True):
    user = User(email=uuid4().hex + "@example.test", first_name="Synthetic",
                last_name="Reviewer", password_hash="unused", is_active=active)
    perm = await db.scalar(select(Permission).where(Permission.name == permission))
    if perm is None:
        perm = Permission(name=permission)
        db.add(perm)
    role = Role(name="annex-" + uuid4().hex)
    db.add_all([user, role])
    await db.flush()
    await db.execute(role_permissions.insert().values(role_id=role.id, permission_id=perm.id))
    for company, enabled in companies.items():
        await db.execute(user_companies.insert().values(user_id=user.id, company_id=company))
        db.add(UserCompanyRole(user_id=user.id, company_id=company, role_id=role.id, is_active=enabled))
    await db.flush()
    return user.id, {"Authorization": "Bearer " + create_access_token(user.id)}


def wire(request):
    result = {k: deepcopy(v) for k, v in request.items() if k not in {"report_id", "company_id"}}
    for key in ("receipt", "deadline", "succession"):
        if result.get(key):
            item = result[key]
            item["content_base64"] = b64encode(item.pop("content")).decode("ascii")
    return result


def metadata(response, status):
    assert response.status_code == status, response.text
    for private in (b"0012345678", b"SYNTHETIC director", b"xml_base64",
                    b"content_base64", b"SYNTHETIC ISOLATED TEST ONLY"):
        assert private not in response.content
    payload = response.json()
    assert payload["official_generation"] == "BLOCKED"
    return payload


@pytest.mark.parametrize("kind,mode", [("d1", "original"), ("d6", "successor")])
async def test_annex_api_authorization_replay_and_private_downloads(annex_engine, kind, mode):
    sessions = async_sessionmaker(annex_engine, expire_on_commit=False)
    async with sessions() as db:
        report, args, preview, command = await prepare(db, kind, mode)
        cid, rid = args["company_id"], args["report_id"]
        other = Company(name="Another synthetic company")
        disabled = Company(name="Inactive synthetic company", is_active=False)
        db.add_all([other, disabled])
        await db.flush()
        actor_id, writer = await account(db, "employees.manage", {cid: True})
        _, reader = await account(db, "employees.read", {cid: True})
        _, outsider = await account(db, "employees.read", {cid: False, other.id: True, disabled.id: True})
        _, inactive = await account(db, "employees.read", {cid: True}, active=False)
        await db.commit()
        assert await count(db) == 0

    async def session():
        async with sessions() as db:
            yield db

    def path(company):
        return f"/api/v1/companies/{company}/payroll-regulatory-reports/{rid}/annex-archive"

    base = path(cid)
    sources = wire(args)
    create = dict(sources=sources, request_key=command["request_key"],
                  expected_archive_sha256=preview.archive_sha256)
    compare = dict(sources=sources, trusted_sha256=preview.archive_sha256)
    expected_xml = b64decode(json.loads(preview.content)["xml_base64"], validate=True)
    with patch.dict(app.dependency_overrides, {get_db: session}, clear=True):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as api:
            assert (await api.get(base)).status_code == 401
            assert (await api.get(base, headers=inactive)).status_code == 401
            assert (await api.get(path(disabled.id), headers=outsider)).status_code == 403
            assert (await api.get(base, headers=reader)).status_code == 404
            for suffix, payload in (("/preview", {"sources": sources}), ("", create), ("/reconcile", compare)):
                assert (await api.post(base + suffix, json=payload, headers=reader)).status_code == 403
                assert (await api.post(base + suffix, json=payload)).status_code == 401

            draft = metadata(await api.post(base + "/preview", headers=writer, json={"sources": sources}), 200)
            assert draft["archive_sha256"] == preview.archive_sha256
            assert draft["xml_sha256"] == sha256(expected_xml).hexdigest()
            for body in (dict(create, actor_id=report.created_by),
                         dict(create, expected_archive_sha256="0" * 64),
                         dict(create, sources=dict(sources, company_id=other.id))):
                response = await api.post(base, json=body, headers=writer)
                assert response.status_code in (409, 422)
                assert b"0012345678" not in response.content and b"SYNTHETIC director" not in response.content
            if mode != "original":
                malformed = deepcopy(create)
                malformed["sources"]["receipt"]["content_base64"] = "PRIVATE-INVALID-BASE64!"
                error = await api.post(base, json=malformed, headers=writer)
                assert error.status_code in (409, 422) and b"PRIVATE-INVALID" not in error.content
            async with sessions() as db:
                assert await count(db) == 0

            saved = metadata(await api.post(base, json=create, headers=writer), 201)
            assert saved["id"] and saved["archive_sha256"] == draft["archive_sha256"]
            assert saved["xml_sha256"] == draft["xml_sha256"]
            retry = await api.post(base, json=create, headers=writer)
            assert retry.status_code in (200, 201) and retry.json()["id"] == saved["id"]
            read = metadata(await api.get(base, headers=reader), 200)
            assert read["id"] == saved["id"] and read["archive_sha256"] == preview.archive_sha256
            for suffix in ("", "/internal.xml", "/packet"):
                assert (await api.get(base + suffix, headers=writer)).status_code == 403
                assert (await api.get(base + suffix, headers=outsider)).status_code == 403
                assert (await api.get(path(other.id) + suffix, headers=outsider)).status_code == 404
            for suffix, data in (("/internal.xml", expected_xml), ("/packet", preview.content)):
                download = await api.get(base + suffix, headers=reader)
                assert download.status_code == 200 and download.content == data
                assert "no-store" in download.headers["cache-control"].lower()

            replay = metadata(await api.post(base + "/reconcile", json=compare, headers=writer), 200)
            assert replay["matched"] is True
            changed = deepcopy(compare)
            if mode == "original":
                changed["sources"]["declaration"]["director_name"] = "Different synthetic director"
            else:
                changed["sources"]["receipt"]["reference"] += "-changed"
            for body in (changed, dict(compare, trusted_sha256="f" * 64)):
                failure = await api.post(base + "/reconcile", json=body, headers=writer)
                assert failure.status_code in (409, 422) and b"0012345678" not in failure.content

    async with sessions() as db:
        assert await count(db) == 1
        retained = await db.get(PayrollAnnexArchive, saved["id"])
        assert (retained.actor_id, retained.company_id, retained.report_id) == (actor_id, cid, rid)
        assert bytes(retained.content) == preview.content
        await still_draft(db, await db.get(type(report), rid))


async def test_personnel_api_exposes_counts_only_for_matching_sources(annex_engine, personnel_engine):
    assert annex_engine is personnel_engine
    sessions = async_sessionmaker(annex_engine, expire_on_commit=False)
    async with sessions() as db:
        report = await _d5(db)
        cid = report.company_id
        witness = await reconcile_saved_personnel(db, company_id=cid, report_id=report.id,
                                                 kind="d5", payroll_period_id=report.payroll_period_id)
        native, = witness["current_personnel_packets"][0]["rows"]
        proof = await _archive(db, report, [dict(native["values"])], 2)
        archive = await db.get(PayrollAnnexArchive, proof["archive_id"])
        _, writer = await account(db, "employees.manage", {cid: True})
        _, reader = await account(db, "employees.read", {cid: True})
        await db.commit()
        base = f"/api/v1/companies/{cid}/payroll-regulatory-reports/{archive.report_id}/annex-archive/personnel"
        body = dict(personnel_report_id=report.id, trusted_sha256=proof["trusted_sha256"])

    async def session():
        async with sessions() as db:
            yield db

    with patch.dict(app.dependency_overrides, {get_db: session}, clear=True):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as api:
            assert (await api.post(base, json=body, headers=reader)).status_code == 403
            wrong = dict(body, trusted_sha256="a" * 64)
            assert (await api.post(base, json=wrong, headers=writer)).status_code == 409
            result = metadata(await api.post(base, json=body, headers=writer), 200)
            assert result["scope"] == "SIBLING_DRAFT"
            assert result["archive_id"] == proof["archive_id"]
            assert result["matched_candidate_cells"] == len(native["physical_xml_candidates"])
            assert not result["historical_personnel_projection_verified"]
            assert "values" not in result and "rows" not in result
