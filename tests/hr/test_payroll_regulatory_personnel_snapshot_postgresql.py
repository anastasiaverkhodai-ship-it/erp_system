"""SYNTHETIC retained snapshots reconciled with independently reviewed personnel."""
import os
from copy import deepcopy
from datetime import date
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
from app.services.payroll_regulatory_hr_snapshot_store import persist_hr_review_snapshot, load_hr_snapshot
from app.services.payroll_regulatory_source_snapshot_service import persist_regulatory_source_snapshot
from app.services.payroll_regulatory_personnel_snapshot import (
    PersonnelSnapshotError, digest, reconcile_saved_personnel, verify_saved_personnel,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.getenv('RUN_POSTGRES_E2E') != '1', reason='Disposable PostgreSQL required')]


async def comparison(db, report):
    scope = dict(company_id=report.company_id, payroll_period_id=report.payroll_period_id,
                 kind=report.report_kind, report_id=report.id)
    witness = await reconcile_saved_personnel(db, **scope)
    assert await verify_saved_personnel(db, comparison=witness, **scope)
    assert witness['official_generation'] == 'BLOCKED' and not witness['historical_personnel_projection_verified']
    fake = deepcopy(witness)
    fake['current_personnel_packets'][0]['rows'][0]['values']['citizenship'] = 1
    del fake['comparison_sha256']
    fake['comparison_sha256'] = digest(fake)
    with pytest.raises(PersonnelSnapshotError, match='newly read'):
        await verify_saved_personnel(db, comparison=fake, **scope)
    with pytest.raises(PersonnelSnapshotError, match='exact company'):
        await reconcile_saved_personnel(db, **(scope | {'company_id': report.company_id + 100000}))
    assert not db.new and not db.dirty and not db.deleted
    return scope, witness


async def test_saved_d1_source_and_subsequent_citizenship_correction(personnel_engine):
    async with AsyncSession(personnel_engine, expire_on_commit=False) as db:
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
        with pytest.raises(PersonnelSnapshotError, match='membership differ'):
            await reconcile_saved_personnel(db, company_id=c.company.id, payroll_period_id=c.period.id,
                                            kind='d1', report_id=report.id)
        rows = await persist_regulatory_source_snapshot(db, company_id=c.company.id, payroll_regulatory_report_id=report.id)
        await db.commit()
        original = rows[0].payload_json
        scope, witness = await comparison(db, report)
        assert witness['retained_source']['row_ids'] == [rows[0].id]
        amendment = body(request_key='SYNTHETIC-correction', value=True, supersedes_id=citizenship.id,
                         correction_reason='SYNTHETIC updated documentary basis for citizenship')
        await review(db, c, await create(db, c, amendment))
        await db.commit()
        with pytest.raises(PersonnelSnapshotError, match='newly read'):
            await verify_saved_personnel(db, comparison=witness, **scope)
        await db.refresh(rows[0])
        assert original == rows[0].payload_json


async def test_saved_d5_event_matches_active_order_and_documented_workplace(personnel_engine):
    async with AsyncSession(personnel_engine, expire_on_commit=False) as db:
        f = await hr_setup(db)
        day = date(2026, 9, 1)
        contract = await hr_contract(db, f, start_date=day)
        c = SimpleNamespace(company=await db.get(Company, f['company']), creator=await db.get(User, f['actor']),
            contract=contract, employee=await db.get(Employee, contract.employee_id),
            reviewer=User(email='synthetic-' + uuid4().hex + '@example.invalid',
                          password_hash='SYNTHETIC', first_name='Independent', last_name='Reviewer', is_active=True))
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
            effective_from=day, effective_to=None, documented_on=day, professional_name='SYNTHETIC profession',
            profession_code='2419.2', position_name=position.name, employment_category='primary',
            evidence_reference='SYNTHETIC actual profession source for candidate review',
            request_key='SYNTHETIC-D5-SNAPSHOT-EVIDENCE', created_by=c.creator.id))
        await db.flush()
        await review(db, c, await create(db, c))
        data = body(request_key='SYNTHETIC-workplace', fact_kind='new_workplace', value=True,
                    workplace_created_on=day, valid_from=day, valid_to=day,
                    employment_contract_id=contract.id, employment_event_id=event.id)
        data['document'].update(document_kind='workplace_record', issued_on=day, received_on=day)
        await review(db, c, await create(db, c, data))
        report = await create_report(db, c.company, c.creator, SimpleNamespace(payroll_period_id=period.id), 'd5', 1)
        saved = await persist_hr_review_snapshot(db, company_id=c.company.id, payroll_regulatory_report_id=report.id)
        await db.commit()
        _, witness = await comparison(db, report)
        assert witness['retained_source']['sha256'] == saved['sha256']
        packet, = witness['current_personnel_packets']
        assert packet['employment_event_id'] == event.id
        assert packet['rows'][0]['physical_xml_candidates']['T1RXXXXG18D'] == '01092026'


async def test_saved_d6_new_review_invalidates_live_comparison_but_keeps_history(personnel_engine):
    async with AsyncSession(personnel_engine, expire_on_commit=False) as db:
        company, actor, contract, calc, *_ = await seed(db)
        employee = await db.get(Employee, contract.employee_id)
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
        saved = await persist_hr_review_snapshot(db, company_id=company.id, payroll_regulatory_report_id=report.id)
        await db.commit()
        scope, witness = await comparison(db, report)
        assert witness['retained_source']['snapshot_id'] == saved['id']
        replacement = await create_evidence(db, company_id=company.id, actor_id=actor.id,
            data=d6_request(contract, calc, 'SYNTHETIC-hr-correction', old.id, False))
        await approve(db, company, reviewer, replacement)
        await db.commit()
        with pytest.raises(PersonnelSnapshotError, match='HR inventory differs'):
            await verify_saved_personnel(db, comparison=witness, **scope)
        assert (await load_hr_snapshot(db, company_id=company.id, snapshot_id=saved['id']))['sha256'] == saved['sha256']
