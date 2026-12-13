"""Cross-contract D1 totals and missing D6 documentation under PostgreSQL."""
from base64 import b64decode
import json
import os
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.company import Company
from app.models.user import User
from app.models.employee import Employee
from app.models.employment_event import EmploymentEvent
from app.schemas.payroll_annex_archive import NativePreview, NativeSave, NativeScope
from app.services import payroll_annex_native as native
from app.services.payroll_annex_retention import inspect_archive
from app.services.payroll_regulatory_form_fields import FormFieldError
from test_payroll_annex_personnel_check_postgresql import (
    _d6, approve, assess, body, create, create_evidence, d6_request, personnel_engine,
    persist_hr_review_snapshot, persist_regulatory_source_snapshot, review, reviewer_id, seed, seed_month,
)
from test_payroll_annex_retention_postgresql import (
    employee_engine, tax_engine, psp_engine, artifact_engine, annex_engine, count, still_draft,
)
from test_payroll_regulatory_hr_snapshot_store_postgresql import create_report


pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_E2E") != "1", reason="Disposable PostgreSQL required")]


def parameters(info):
    return dict(personnel_report_id=info["personnel_report_id"], comparison_sha256=info["comparison_sha256"],
                declaration={"director_identity": "0012345678", "director_name": "SYNTHETIC director",
                             "filing_date": "2026-10-15"}, tax_office_code="2601")


async def test_two_contracts_one_employee_bound_to_distinct_d1_rows(annex_engine, personnel_engine):
    assert annex_engine is personnel_engine
    async with AsyncSession(annex_engine, expire_on_commit=False) as db:
        case = await seed_month(db, peers=True)
        case.company.edrpou, case.employee.tax_number = "12345678", "0012345678"
        for kind, value in (("gender", "Ж"), ("citizenship", True)):
            info = body(request_key="SYNTHETIC-" + kind, fact_kind=kind, value=value)
            await review(db, case, await create(db, case, info))
        for contract, calculation in zip(case.contracts, case.calculations, strict=True):
            day = contract.start_date
            hire = EmploymentEvent(company_id=case.company.id, employment_contract_id=contract.id,
                event_type="hire", effective_date=day, order_date=day, order_number=f"SYNTHETIC {contract.id}",
                reason="SYNTHETIC persisted hire source", request_key=f"SYNTHETIC-hire-{contract.id}",
                before_state={}, after_state={}, request_payload={}, created_by=case.creator.id)
            db.add(hire)
            await db.flush()
            await assess(db, case, calculation)
            for kind in ("nonfixed_work_time", "new_workplace"):
                info = body(request_key=f"SYNTHETIC-{kind}-{contract.id}", fact_kind=kind, value=False,
                            employment_contract_id=contract.id)
                info["document"]["document_kind"] = "employment_order"
                if kind == "new_workplace":
                    info["employment_event_id"] = hire.id
                await review(db, case, await create(db, case, info))

        source = await create_report(db, case.company, case.creator, case.calculations[0], "d1", 1)
        await db.commit()
        await persist_regulatory_source_snapshot(db, company_id=case.company.id,
                                                 payroll_regulatory_report_id=source.id)
        draft = await create_report(db, case.company, case.creator, case.calculations[0], "d1", 2)
        await db.commit()
        scope = dict(company_id=case.company.id, report_id=draft.id)
        info = await native.requirements(db, **scope, data=NativeScope(personnel_report_id=source.id))
        assert not info["source_blockers"]
        assert {r["payroll_calculation_id"] for r in info["rows"]} == {c.id for c in case.calculations}
        assert len({r["row_sha256"] for r in info["rows"]}) == 2
        extras = [dict(row_no=r["row_no"], row_sha256=r["row_sha256"],
                       insured_category="1", special_service=0) for r in info["rows"]]
        for wrong in (extras[:1], extras[::-1], [extras[0], dict(extras[1], row_sha256=extras[0]["row_sha256"])],
                      [extras[0], dict(extras[1], insured_category="999")]):
            with pytest.raises(FormFieldError):
                await native.preview(db, **scope, data=NativePreview(**parameters(info), supplements=wrong))
        assert await count(db) == 0
        request = dict(**parameters(info), supplements=extras)
        proposal, coverage = await native.preview(db, **scope, data=NativePreview(**request))
        assert coverage["rows_compared"] == 2
        assert coverage["unverified_declared_cells"] >= 6
        data = NativeSave(**request, request_key=uuid4().hex, expected_archive_sha256=proposal.archive_sha256)
        row, checks = await native.save(db, **scope, actor_id=case.creator.id, data=data)
        await db.commit()
        packet, document = inspect_archive(row)
        assert document == b64decode(json.loads(proposal.content)["xml_base64"])
        assert checks == coverage
        assert packet["preview"]["totals"] == {
            "gross_accrued": "4000.00", "usc_base": "4000.00", "usc_accrued": "880.00"}
        assert await count(db) == 1
        await still_draft(db, draft)


async def test_missing_d6_basis_cannot_be_filled_from_an_unverified_code(annex_engine, personnel_engine):
    assert annex_engine is personnel_engine
    async with AsyncSession(annex_engine, expire_on_commit=False) as db:
        company, actor, contract, calc, *_ = await seed(db)
        company.edrpou = "12345678"
        employee = await db.get(Employee, contract.employee_id)
        employee.tax_number = "0012345678"
        reviewer = await reviewer_id(db, company, actor)
        case = SimpleNamespace(company=company, creator=actor, contract=contract, employee=employee,
                               reviewer=SimpleNamespace(id=reviewer))
        await db.flush()
        await review(db, case, await create(db, case))
        data = d6_request(contract, calc, "SYNTHETIC-d6-missing")
        evidence = await create_evidence(db, company_id=company.id, actor_id=actor.id, data=data)
        await approve(db, company, reviewer, evidence)
        source = await create_report(db, company, actor, calc, "d6", 1)
        await persist_hr_review_snapshot(db, company_id=company.id, payroll_regulatory_report_id=source.id)
        draft = await create_report(db, company, actor, calc, "d6", 2)
        await db.commit()
        scope = dict(company_id=company.id, report_id=draft.id)
        info = await native.requirements(db, **scope, data=NativeScope(personnel_report_id=source.id))
        assert "D6_DOCUMENTED_INTERVAL_REQUIRED" in info["source_blockers"]
        assert "special_service_code" in info["rows"][0]["missing_fields"]
        with pytest.raises(FormFieldError):
            await native.preview(db, **scope, data=NativePreview(**parameters(info)))
        with pytest.raises(ValueError):
            NativePreview(**parameters(info), supplements=[dict(row_no=1, special_service_code="ЗПЗ013А1")])
        assert await count(db) == 0
        await still_draft(db, draft)


async def test_failure_after_insert_rolls_back_archive_but_keeps_hr_snapshot(
    annex_engine, personnel_engine, monkeypatch,
):
    # Simulate the second source read failing after the real INSERT and its
    # SQL controls. Observe the savepoint without rolling back the whole session.
    assert annex_engine is personnel_engine
    async with AsyncSession(annex_engine, expire_on_commit=False) as db:
        source = await _d6(db)
        company = await db.get(Company, source.company_id)
        actor = await db.get(User, source.created_by)
        draft = await create_report(db, company, actor, source, "d6", 2)
        await db.commit()
        scope = dict(company_id=company.id, report_id=draft.id)
        request = NativeScope(personnel_report_id=source.id)
        info = await native.requirements(db, **scope, data=request)
        proposal, _ = await native.preview(db, **scope, data=NativePreview(**parameters(info)))
        command = NativeSave(**parameters(info), request_key=uuid4().hex,
                             expected_archive_sha256=proposal.archive_sha256)
        collect = native._collect
        calls = []

        async def change_after_insert(*args):
            details, rows = await collect(*args)
            calls.append(await count(db))
            if len(calls) == 2:
                details["comparison_sha256"] = "0" * 64
            return details, rows

        with monkeypatch.context() as patch:
            patch.setattr(native, "_collect", change_after_insert)
            with pytest.raises(FormFieldError):
                await native.save(db, **scope, actor_id=actor.id, data=command)
        assert calls == [0, 1]
        assert await count(db) == 0
        assert await native.requirements(db, **scope, data=request) == info
        saved, _ = await native.save(db, **scope, actor_id=actor.id, data=command)
        await db.commit()
        assert saved.content == proposal.content and await count(db) == 1
        await still_draft(db, draft)
