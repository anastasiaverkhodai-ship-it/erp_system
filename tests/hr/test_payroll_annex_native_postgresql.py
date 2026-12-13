"""Native D1/D5/D6 original drafts. Real JWT, sealed sources, isolated PostgreSQL."""
from base64 import b64decode
from copy import deepcopy
from hashlib import sha256
import os
import re
from unittest.mock import patch
from uuid import uuid4
import xml.etree.ElementTree as ET

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.database import get_db
from app.main import app
from app.models.company import Company
from app.models.payroll_annex_archive import PayrollAnnexArchive
from app.models.user import User
from app.services.payroll_regulatory_personnel_snapshot import reconcile_saved_personnel
from test_payroll_annex_api_postgresql import account, metadata
from test_payroll_annex_personnel_check_postgresql import _d1, _d5, _d6, personnel_engine
from test_payroll_annex_retention_postgresql import (
    employee_engine, tax_engine, psp_engine, artifact_engine, annex_engine, count, still_draft,
)
from test_payroll_regulatory_hr_snapshot_store_postgresql import create_report


pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_E2E") != "1", reason="Disposable PostgreSQL required")]


@pytest.mark.parametrize("kind", ["d1", "d5", "d6"])
async def test_native_annex_from_personnel_snapshot_to_immutable_xml(annex_engine, personnel_engine, kind):
    assert annex_engine is personnel_engine
    sessions = async_sessionmaker(annex_engine, expire_on_commit=False)
    async with sessions() as db:
        source = await {"d1": _d1, "d5": _d5, "d6": _d6}[kind](db)
        cid, pid = source.company_id, source.payroll_period_id
        company = await db.get(Company, cid)
        creator = await db.get(User, source.created_by)
        sibling = await create_report(db, company, creator, source, kind, 2)
        target = await create_report(db, company, creator, source, kind, 3)
        rid, sid = target.id, sibling.id
        scope = dict(company_id=cid, report_id=sid, kind=kind, payroll_period_id=pid)
        actor, writer = await account(db, "employees.manage", {cid: True})
        _, reader = await account(db, "employees.read", {cid: True})
        _, disabled = await account(db, "employees.manage", {cid: False})
        await db.commit()
        assert rid != sid and await count(db) == 0

    async def session():
        async with sessions() as db:
            yield db

    base = f"/api/v1/companies/{cid}/payroll-regulatory-reports/{rid}/annex-archive"
    request = {"personnel_report_id": sid}
    declaration = dict(filing_date="2026-10-15", director_identity="0012345678",
                       director_name="SYNTHETIC director")
    additions = {"insured_category": "1", "special_service": 0} if kind == "d1" else {}
    with patch.dict(app.dependency_overrides, {get_db: session}, clear=True):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as api:

            async def post(suffix, payload, expected=200):
                url = base + "/native/" + suffix
                assert (await api.post(url, json=payload, headers=reader)).status_code == 403
                assert (await api.post(url, json=payload, headers=disabled)).status_code == 403
                response = await api.post(url, json=payload, headers=writer)
                result = metadata(response, expected)
                assert result["comparison_sha256"] == comparison
                assert "values" not in result and "physical_xml_candidates" not in result
                assert "no-store" in response.headers["cache-control"].lower()
                return result

            async def reject(suffix, payload, codes=(409, 422)):
                response = await api.post(base + suffix, json=payload, headers=writer)
                assert response.status_code in codes, response.text
                assert b"0012345678" not in response.content and b"SYNTHETIC director" not in response.content

            req_url = base + "/native/requirements"
            # Capture must be explicit, company-bound and atomic. A bogus
            # correction must not leave the newly inserted snapshot behind.
            await reject("/native/requirements", request)
            await reject("/native/capture", dict(request, personnel_report_id=rid))
            await reject("/native/capture", dict(request, personnel_report_id=sid + 100000))
            await reject("/native/capture", dict(request, correction_snapshot_id=9999))
            await reject("/native/requirements", request)
            capture = base + "/native/capture"
            assert (await api.post(capture, json=request, headers=reader)).status_code == 403
            assert (await api.post(capture, json=request, headers=disabled)).status_code == 403
            first = metadata(await api.post(capture, json=request, headers=writer), 200)
            async with sessions() as db:
                before = await reconcile_saved_personnel(db, **scope)
                await still_draft(db, await db.get(type(target), rid))
            native, = before["current_personnel_packets"][0]["rows"]
            expected_row = dict(native["values"], **additions)
            comparison = before["comparison_sha256"]
            assert first == await post("capture", request)
            assert (await api.post(req_url, json=request)).status_code == 401
            await reject("/native/requirements", {"personnel_report_id": sid + 100000}, (404, 409, 422))
            await reject("/native/requirements", {"personnel_report_id": rid}, (404, 409, 422))
            requirements = await post("requirements", request)
            assert requirements["kind"] == kind
            row, = requirements["rows"]
            assert row["row_no"] == 1 and set(row["missing_fields"]) == set(additions)
            assert re.fullmatch(r"[a-f0-9]{64}", row["row_sha256"])
            assert not {"values", "source_proof", "physical_xml_candidates"}.intersection(row)
            supplement = dict(row_no=1, row_sha256=row["row_sha256"], **additions)
            preview = dict(request, comparison_sha256=comparison, declaration=declaration,
                           tax_office_code="2601", supplements=[supplement] if additions else [])
            await reject("/native/preview", dict(preview, comparison_sha256="0" * 64))
            await reject("/native/preview", dict(preview, rows=[expected_row]))
            await reject("/native/preview", dict(preview, declaration=dict(declaration, company_name="Override")))
            await reject("/native/preview", dict(preview, supplements=[dict(supplement, first_name="Override")]))
            if additions:
                for invalid in ([], [supplement, supplement], [dict(supplement, row_no=2)],
                                [dict(supplement, row_sha256="f" * 64)],
                                [dict(supplement, gross_accrued="0.01")]):
                    await reject("/native/preview", dict(preview, supplements=invalid))
            else:
                await reject("/native/preview", dict(preview, supplements=[dict(supplement, special_service=0)]))

            draft = await post("preview", preview)
            assert draft["draft_scope"]["report_id"] == rid and draft["draft_scope"]["company_id"] == cid
            assert draft["row_count"] == 1 and draft["document_type"] == "original"
            assert draft["statutory_mapping_approved"] is draft["regulator_accepted"] is False
            digest = draft["archive_sha256"]
            save = dict(preview, expected_archive_sha256=digest, request_key=uuid4().hex)
            await reject("/native/save", dict(save, expected_archive_sha256="0" * 64))
            await reject("/native/save", dict(save, comparison_sha256="0" * 64))
            await reject("/native/save", dict(save, actor_id=source.created_by))
            async with sessions() as db:
                assert await count(db) == 0
            saved = await post("save", save, 201)
            assert saved["archive_sha256"] == digest
            await reject("/native/capture", request)
            assert (await post("save", save, 201))["id"] == saved["id"]
            read = metadata(await api.get(base, headers=reader), 200)
            assert read["id"] == saved["id"] and read["archive_sha256"] == digest

            packet = await api.get(base + "/packet", headers=reader)
            xml = await api.get(base + "/internal.xml", headers=reader)
            assert packet.status_code == xml.status_code == 200
            assert sha256(packet.content).hexdigest() == digest
            assert sha256(xml.content).hexdigest() == read["xml_sha256"] == draft["xml_sha256"]
            assert b64decode(packet.json()["xml_base64"], validate=True) == xml.content
            body = ET.fromstring(xml.content).find("DECLARBODY")
            assert body.findtext("HZ") == "1" and body.findtext("HTIN") == "12345678"
            cells = {cell.tag: cell.text for cell in body if cell.get("ROWNUM") == "1"}
            assert all(cells[tag] == value for tag, value in native["physical_xml_candidates"].items())
            if additions:
                assert cells["T1RXXXXG8"] == "1" and cells["T1RXXXXG23"] == "0"

            replay = dict(preview, trusted_sha256=digest)
            assert (await post("reconcile", replay))["matched"] is True
            await reject("/native/reconcile", dict(replay, trusted_sha256="f" * 64))
            await reject("/native/reconcile", dict(replay, comparison_sha256="0" * 64))
            altered = deepcopy(replay)
            altered["declaration"]["director_name"] = "Another director"
            await reject("/native/reconcile", altered)

            # A manual packet, even with identical physical rows, lacks the native witness binding.
            raw = dict(kind=kind, declaration=declaration, tax_office_code="2601",
                       document_number=1, rows=[expected_row])
            await reject("/reconcile", dict(sources=raw, trusted_sha256=digest))
            await reject("/reconcile", dict(sources=dict(raw, native_comparison_sha256=comparison),
                                            trusted_sha256=digest))
            match = metadata(await api.post(base + "/personnel", headers=writer,
                                            json=dict(request, trusted_sha256=digest)), 200)
            assert match["scope"] == "SIBLING_DRAFT" and match["rows_compared"] == 1
            assert match["matched_candidate_cells"] == len(native["physical_xml_candidates"])
            assert not match["historical_personnel_projection_verified"]

            async with sessions() as db:
                assert await count(db) == 1
                retained = await db.get(PayrollAnnexArchive, saved["id"])
                assert retained.actor_id == actor and bytes(retained.content) == packet.content
                assert await reconcile_saved_personnel(db, **scope) == before
                await still_draft(db, await db.get(type(target), rid))
                # Change a live header source after the packet was retained.
                company = await db.get(Company, cid)
                company.name = "Renamed synthetic native issuer"
                await db.commit()
            await reject("/native/reconcile", replay)
            historical = await api.get(base + "/packet", headers=reader)
            assert historical.status_code == 200 and historical.content == packet.content
