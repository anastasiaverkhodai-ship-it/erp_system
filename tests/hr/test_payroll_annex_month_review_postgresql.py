"""Synthetic current payroll and retained annexes. Isolated PostgreSQL + real ASGI/JWT."""
from copy import deepcopy
import json
import os
from unittest.mock import patch

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.database import get_db
from app.main import app
from app.models.company import Company
from app.models.payroll import PayrollPeriod
from app.services.payroll_annex_month_review import MonthReview, review_month
from app.services.payroll_regulatory_personnel_snapshot import reconcile_saved_personnel
from app.services.payroll_tax_policy_correction_source import source_hash
from test_payroll_annex_api_postgresql import account
from test_payroll_annex_personnel_check_postgresql import _archive, _d1, _d5, _d6, personnel_engine
from test_payroll_annex_retention_postgresql import (
    employee_engine, tax_engine, psp_engine, artifact_engine, annex_engine, count,
)
from test_payroll_regulatory_artifact_postgresql import setup, persist
from test_payroll_regulatory_form_fields import row
from test_payroll_regulatory_hr_snapshot_store_postgresql import create_report


pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_E2E") != "1", reason="Disposable PostgreSQL required")]


def _verify(result):
    assert set(result["reports"]) == {"d1", "4df", "d5", "d6"}
    assert result["comparison_sha256"] == source_hash(
        {key: value for key, value in result.items() if key != "comparison_sha256"})
    assert result["review_only"] is True and result["official_generation"] == "BLOCKED"
    assert all(result[key] is False for key in ("historical_personnel_projection_verified",
        "signatory_authority_verified", "statutory_mapping_approved", "regulator_accepted", "applicability_assessed"))
    assert not any(token in json.dumps(result) for token in ("0012345678", "4000.00", "SYNTHETIC", "xml_base64"))


@pytest.mark.parametrize("kind", ["d1", "d5", "d6"])
async def test_live_personnel_source_cells_and_report_choice(annex_engine, personnel_engine, kind):
    assert annex_engine is personnel_engine
    sessions = async_sessionmaker(annex_engine, expire_on_commit=False)
    async with sessions() as db:
        source = await {"d1": _d1, "d5": _d5, "d6": _d6}[kind](db)
        cid, sid, pid = source.company_id, source.id, source.payroll_period_id
        month = (await db.get(PayrollPeriod, pid)).start_date.isoformat()[:7]
        query = MonthReview(month=month)
        empty = await review_month(db, company_id=cid, data=query)
        assert empty["reports"][kind]["status"] == "NO_ARCHIVE"
        assert empty["reports"][kind]["source_id"] == sid
        witness = await reconcile_saved_personnel(db, company_id=cid, report_id=sid, kind=kind, payroll_period_id=pid)
        native, = witness["current_personnel_packets"][0]["rows"]
        candidate = dict(native["values"])
        if kind == "d1":
            candidate.update(insured_category="1", special_service=0)
        proof = await _archive(db, source, [candidate], 2)
        result = await review_month(db, company_id=cid, data=query)
        _verify(result)
        item = result["reports"][kind]
        assert item["status"] == "CURRENT_CELLS_MATCH"
        assert item["source_sha256"] == witness["comparison_sha256"]
        assert item["archive_sha256"] == proof["trusted_sha256"]
        assert item["rows_compared"] == 1 and item["matched_candidate_cells"] > 0
        assert result["accrued_gross"]["status"] == "NOT_COMPARED"
        await _archive(db, source, [dict(candidate, first_name="Інше")], 3)
    async with sessions() as db:
        ambiguous = await review_month(db, company_id=cid, data=query)
        options = ambiguous["reports"][kind]
        assert options["status"] == "CHOOSE_ARCHIVE" and options["report_id"] is None
        original, changed = options["archive_choices"]
        assert original == item["report_id"]

        async def chosen(archive, personnel):
            request = MonthReview(month=month, **{kind + "_report_id": archive, kind + "_source_id": personnel})
            return await review_month(db, company_id=cid, data=request)

        assert (await chosen(original, sid))["reports"][kind]["status"] == "CURRENT_CELLS_MATCH"
        assert (await chosen(changed, sid))["reports"][kind]["status"] == "SOURCE_CHECK_FAILED"
        with pytest.raises(ValueError):
            await chosen(original, changed)
        with pytest.raises(ValueError):
            await chosen(sid, sid)
        assert await count(db) == 2 and not (db.new or db.dirty or db.deleted)


@pytest.mark.parametrize("paid,combined", [(True, False), (False, True)])
async def test_month_api_4df_full_source_and_per_person_d1_comparison(annex_engine, paid, combined):
    sessions = async_sessionmaker(annex_engine, expire_on_commit=False)
    async with sessions() as db:
        case = await setup(db, paid=paid, combined=combined)
        saved = await persist(db, case)
        cid = case.company.id
        report = await create_report(db, case.company, case.creator, case.report, "d1", 1)
        sample = dict(row("d1"), income_month=9, gross_accrued="4000.00", usc_base="4000.00", usc_accrued="880.00")
        await _archive(db, report, [sample], 2)
        await _archive(db, report, [dict(sample, gross_accrued="4000.01", usc_base="4000.01")], 3)
        await _archive(db, report, [dict(sample, insured_identity="0012345679")], 4)
        _, writer = await account(db, "employees.manage", {cid: True})
        _, reader = await account(db, "employees.read", {cid: True})
        _, disabled = await account(db, "employees.manage", {cid: False})
        await db.commit()

    async def session():
        async with sessions() as db:
            yield db

    url = f"/api/v1/companies/{cid}/payroll-annexes/month-review"
    request = dict(month="2026-09")
    with patch.dict(app.dependency_overrides, {get_db: session}, clear=True):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as api:

            async def post(payload, status=200, headers=writer):
                before = deepcopy(payload)
                reply = await api.post(url, json=payload, headers=headers)
                assert payload == before
                assert reply.status_code == status, reply.text
                assert "SYNTHETIC" not in reply.text
                if status == 200:
                    assert reply.headers["cache-control"] == "no-store"
                    assert reply.headers["x-erp-filing-status"] == "BLOCKED"
                    _verify(reply.json())
                    return reply.json()

            await post(request, 401, {})
            await post(request, 403, reader)
            await post(request, 403, disabled)
            await post(dict(request, company_id=cid), 422)
            await post(dict(request, gross="SYNTHETIC"), 422)
            await post(dict(request, d1_report_id=True), 422)
            await post(dict(request, month="2026-13"), 422)
            await post(dict(request, month="2026-10"), 404)
            await post(dict(request, d1_report_id=case.report.id), 409)
            result = await post(request)
            tax = result["reports"]["4df"]
            assert tax["status"] == "CURRENT_PAYROLL_MATCH" and tax["employee_count"] == 1
            assert tax["archive_sha256"] == saved["artifact_sha256"]
            assert tax["calculation_count"] == len(case.calculations)
            assert result["reports"]["d5"]["status"] == result["reports"]["d6"]["status"] == "NO_ARCHIVE"
            correct, changed, other = result["reports"]["d1"]["archive_choices"]
            selected = dict(request, d1_report_id=correct)
            matched = await post(selected)
            assert matched == await post(selected)
            assert matched["reports"]["d1"]["status"] == "NO_SOURCE"
            assert matched["accrued_gross"] == dict(status="GROSS_MATCH", persons_compared=1,
                                                     different_amounts=0, unmatched_identities=0)
            for rid, delta, missing in ((changed, 1, 0), (other, 0, 2)):
                check = await post(dict(request, d1_report_id=rid))
                assert check["accrued_gross"]["status"] == "GROSS_DIFFERS"
                assert check["accrued_gross"]["different_amounts"] == delta
                assert check["accrued_gross"]["unmatched_identities"] == missing
                assert check["comparison_sha256"] != matched["comparison_sha256"]
            async with sessions() as db:
                assert await count(db) == 3
                company = await db.get(Company, cid)
                company.name = "Renamed synthetic company"
                await db.commit()
            drift = await post(selected)
            assert drift["reports"]["4df"]["status"] == "SOURCE_CHANGED"
            assert drift["reports"]["d1"]["status"] == "COMPANY_CHANGED"
            assert drift["accrued_gross"]["status"] == "NOT_COMPARED"
