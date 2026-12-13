"""Synthetic payroll and personnel facts, real committed snapshots, XML and isolated PostgreSQL."""
import json
import os
from datetime import date, datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from test_employee_foundation import employee_engine
from test_payroll_tax_policy_corrections_postgresql import tax_engine
from test_payroll_psp_claims_postgresql import psp_engine
from test_payroll_personnel_reporting_facts_postgresql import personnel_engine, create, review, body
from test_payroll_psp_monthly_postgresql import seed_month, assess
from test_payroll_regulatory_hr_snapshot_store_postgresql import create_report
from test_payroll_regulatory_readiness_postgresql import seed
from test_payroll_d6_evidence_postgresql import request as d6_request, reviewer_id, approve
from test_employment_structure import setup as hr_setup, contract as hr_contract
from test_employment_events import event as hr_event
from app.models.employee import Employee
from app.models.company import Company
from app.models.user import User
from app.models.position import Position
from app.models.payroll import PayrollPeriod
from app.models.payroll_d5_professional_evidence import PayrollD5ProfessionalEvidence
from app.models.employment_event import EmploymentEvent
from app.services.employment_event_service import create_employment_event
from app.services.payroll_d6_evidence_service import create_evidence
from app.services.payroll_regulatory_hr_snapshot_store import persist_hr_review_snapshot
from app.services.payroll_regulatory_source_snapshot_service import persist_regulatory_source_snapshot
from app.services.payroll_regulatory_personnel_snapshot import reconcile_saved_personnel
from app.services.payroll_regulatory_draft_archive import create_draft_archive
from app.services.payroll_annex_retention import retain
from app.services.payroll_annex_personnel_check import compare_personnel, AnnexPersonnelError
from test_payroll_annex_retention_postgresql import annex_engine, artifact_engine


pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.getenv("RUN_POSTGRES_E2E") != "1", reason="Disposable PostgreSQL required")]


async def _d1(db):
    c = await seed_month(db)
    c.employee.tax_number = '0012345678'
    c.company.edrpou = '12345678'
    day = c.contract.start_date
    event = EmploymentEvent(company_id=c.company.id, employment_contract_id=c.contract.id, event_type='hire',
        effective_date=day, order_date=day, order_number='SYNTHETIC native hire order',
        reason='SYNTHETIC persisted hire source', request_key='SYNTHETIC-hire-source',
        before_state={}, after_state={}, request_payload={}, created_by=c.creator.id)
    db.add(event)
    await db.flush()
    await assess(db, c, c.calculations[0])
    citizenship = await create(db, c)
    await review(db, c, citizenship)
    for kind, value in [('gender', 'Ж'), ('nonfixed_work_time', False), ('new_workplace', False)]:
        data = body(request_key='SYNTHETIC-' + kind, fact_kind=kind, value=value)
        if kind != 'gender':
            data['employment_contract_id'] = c.contract.id
            data['document']['document_kind'] = 'employment_order'
        if kind == 'new_workplace':
            data['employment_event_id'] = event.id
        await review(db, c, await create(db, c, data))
    report = await create_report(db, c.company, c.creator, c.calculations[0], 'd1', 1)
    await db.commit()
    await persist_regulatory_source_snapshot(db, company_id=c.company.id, payroll_regulatory_report_id=report.id)
    await db.commit()
    return report


async def _d5(db):
    f = await hr_setup(db)
    day = date(2026, 9, 1)
    contract = await hr_contract(db, f, start_date=day)
    c = SimpleNamespace(company=await db.get(Company, f['company']), creator=await db.get(User, f['actor']),
        contract=contract, employee=await db.get(Employee, contract.employee_id),
        reviewer=User(email='synthetic-' + uuid4().hex + '@example.invalid',
                      password_hash='SYNTHETIC', first_name='Independent', last_name='Reviewer', is_active=True))
    c.company.edrpou = '12345678'
    c.employee.tax_number = '0012345678'
    period = PayrollPeriod(company_id=c.company.id, year=2026, month=9, start_date=day,
                           end_date=date(2026, 9, 30), status='draft', created_by=c.creator.id)
    db.add_all([c.reviewer, period])
    await db.flush()
    event = await create_employment_event(db, company_id=c.company.id, contract_id=contract.id,
        data=hr_event('hire', day, 'SYNTHETIC-D5-SNAPSHOT-HIRE'), created_by=c.creator.id)
    position = await db.get(Position, contract.position_id)
    db.add(PayrollD5ProfessionalEvidence(company_id=c.company.id, employee_id=c.employee.id,
        employment_contract_id=contract.id, employment_event_id=event.id, position_id=position.id,
        effective_from=day, effective_to=None, documented_on=day, professional_name='Бухгалтер',
        profession_code='3433', position_name=position.name, employment_category='primary',
        evidence_reference='SYNTHETIC actual profession source for candidate review',
        request_key='SYNTHETIC-D5-SNAPSHOT-EVIDENCE', created_by=c.creator.id))
    await db.flush()
    await review(db, c, await create(db, c))
    data = body(request_key='SYNTHETIC-workplace', fact_kind='new_workplace', value=True,
                workplace_created_on=day, valid_from=day, valid_to=day,
                employment_contract_id=contract.id, employment_event_id=event.id)
    data['document'].update(document_kind='workplace_record', issued_on=day, received_on=day)
    await review(db, c, await create(db, c, data))
    period.status = 'finalized'
    period.finalized_by = c.creator.id
    period.finalized_at = datetime.now(timezone.utc)
    await db.flush()
    report = await create_report(db, c.company, c.creator, SimpleNamespace(payroll_period_id=period.id), 'd5', 1)
    await persist_hr_review_snapshot(db, company_id=c.company.id, payroll_regulatory_report_id=report.id)
    await db.commit()
    return report


async def _d6(db):
    company, actor, contract, calc, *_ = await seed(db)
    employee = await db.get(Employee, contract.employee_id)
    company.edrpou = '12345678'
    employee.tax_number = '0012345678'
    reviewer = await reviewer_id(db, company, actor)
    c = SimpleNamespace(company=company, creator=actor, employee=employee, contract=contract,
                        reviewer=SimpleNamespace(id=reviewer))
    await db.flush()
    await review(db, c, await create(db, c))
    data = d6_request(contract, calc, 'SYNTHETIC-hr-snapshot')
    data.intervals[0].basis_code_candidate = 'ЗПЗ013А1'
    old = await create_evidence(db, company_id=company.id, actor_id=actor.id, data=data)
    await approve(db, company, reviewer, old)
    report = await create_report(db, company, actor, calc, 'd6', 1)
    await persist_hr_review_snapshot(db, company_id=company.id, payroll_regulatory_report_id=report.id)
    await db.commit()
    return report


async def _archive(db, report, rows, revision):
    company = await db.get(Company, report.company_id)
    user = await db.get(User, report.created_by)
    sibling = await create_report(db, company, user, report, report.report_kind, revision)
    await db.commit()
    inputs = dict(company_id=company.id, report_id=sibling.id, kind=report.report_kind, rows=rows,
                  declaration=dict(filing_date='2026-10-15', director_identity='0012345678',
                                   director_name='SYNTHETIC director'), tax_office_code='2601')
    proof = await create_draft_archive(db, **inputs)
    retained = await retain(db, actor_id=user.id, request_key=uuid4().hex,
                            expected_archive_sha256=proof.archive_sha256, **inputs)
    await db.commit()
    return dict(company_id=company.id, personnel_report_id=report.id,
                archive_id=retained.id, trusted_sha256=proof.archive_sha256)


@pytest.mark.parametrize('kind', ['d1','d5','d6'])
async def test_retained_original_against_separate_personnel_draft(annex_engine, personnel_engine, kind):
    assert annex_engine is personnel_engine
    async with AsyncSession(annex_engine, expire_on_commit=False) as db:
        report = await {'d1':_d1, 'd5':_d5, 'd6':_d6}[kind](db)
        witness = await reconcile_saved_personnel(db, company_id=report.company_id, report_id=report.id,
                                                 kind=kind, payroll_period_id=report.payroll_period_id)
        native, = witness['current_personnel_packets'][0]['rows']
        candidate = dict(native['values'])
        if kind == 'd1':
            candidate.update(insured_category='1', special_service=0)
        scope = await _archive(db, report, [candidate], 2)
        drift = await _archive(db, report, [dict(candidate, first_name='Інше')], 3)

    async with AsyncSession(annex_engine, expire_on_commit=False) as db:
        result = await compare_personnel(db, **scope)
        assert result['status'] == 'CURRENT_PERSONNEL_CANDIDATE_CELLS_MATCH'
        assert result['scope'] == 'SIBLING_DRAFT' and result['rows_compared'] == 1
        assert result['matched_candidate_cells'] == len(native['physical_xml_candidates'])
        assert not result['historical_personnel_projection_verified']
        assert result['official_generation'] == 'BLOCKED' and not result['statutory_mapping_approved']
        if kind == 'd1':
            assert result['unverified_declared_cells'] >= 3
        assert '0012345678' not in json.dumps(result)
        with pytest.raises(AnnexPersonnelError):
            await compare_personnel(db, **drift)
        with pytest.raises(AnnexPersonnelError):
            await compare_personnel(db, **dict(scope, trusted_sha256='0'*64))
        with pytest.raises(ValueError):
            await compare_personnel(db, **dict(scope, personnel_report_id=scope['personnel_report_id'] + 100000))
        assert not db.new and not db.dirty and not db.deleted
