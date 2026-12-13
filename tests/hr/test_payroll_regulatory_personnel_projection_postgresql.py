"""SYNTHETIC native D1/D5/D6 candidates on isolated PostgreSQL only."""
import os
from copy import deepcopy
from datetime import date
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from test_employee_foundation import employee_engine
from test_payroll_tax_policy_corrections_postgresql import tax_engine, _rows
from test_payroll_psp_claims_postgresql import psp_engine
from test_payroll_personnel_reporting_facts_postgresql import personnel_engine, create, review, body
from test_payroll_psp_monthly_postgresql import seed_month, assess
from test_payroll_regulatory_readiness_postgresql import seed
from test_payroll_d6_evidence_postgresql import request as d6_request, reviewer_id, approve as approve_d6
from test_employment_structure import setup as hr_setup, contract as hr_contract
from test_employment_events import event as hr_event
from app.models.employee import Employee
from app.models.company import Company
from app.models.user import User
from app.models.position import Position
from app.models.payroll import PayrollCalculation, PayrollCalculationLine
from app.models.payroll_statutory import PayrollStatutoryResult, PayrollStatutoryResultLine, PayrollStatutoryLineSource
from app.models.payroll_d5_professional_evidence import PayrollD5ProfessionalEvidence
from app.models.employment_event import EmploymentEvent
from app.models.payroll_personnel_reporting_fact import PayrollPersonnelReportingFact, PayrollPersonnelReportingFactReview
from app.services.employment_event_service import create_employment_event
from app.services.payroll_d6_evidence_service import create_evidence
from app.services.payroll_personnel_reporting_fact_service import PersonnelFactError
from app.services.payroll_regulatory_personnel_projection import (
    FormFieldError, digest, project_documented_personnel, verify_documented_personnel,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.getenv('RUN_POSTGRES_E2E') != '1', reason='Disposable PostgreSQL required')]
HISTORY = (Employee, EmploymentEvent, PayrollD5ProfessionalEvidence, PayrollPersonnelReportingFact,
           PayrollPersonnelReportingFactReview, PayrollCalculation, PayrollCalculationLine,
           PayrollStatutoryResult, PayrollStatutoryResultLine, PayrollStatutoryLineSource)


async def reviewed_facts(db, employee, start, end):
    fact, review_row = PayrollPersonnelReportingFact, PayrollPersonnelReportingFactReview
    rows = (await db.execute(select(fact.fact_kind, fact.employment_contract_id, fact.payload)
        .join(review_row, (review_row.fact_id == fact.id) & (review_row.company_id == fact.company_id))
        .where(fact.company_id == employee.company_id, fact.employee_id == employee.id,
               fact.valid_from <= start, fact.valid_to >= end, review_row.decision == 'approved',
               review_row.reviewed_by != fact.created_by, review_row.reviewed_fingerprint == fact.fingerprint,
               review_row.reviewed_source_sha256 == fact.source_sha256))).all()
    facts = {(kind, contract): payload for kind, contract, payload in rows}
    assert len(facts) == len(rows) and facts
    return facts


async def exact_physical_cells(db, scope, packet, index, expected, absent):
    """Fixed v11 test oracle. Change exactly one candidate, reseal and verify against PostgreSQL."""
    assert packet['form_code'] == {'d1': 'J0510111', 'd5': 'J0510511', 'd6': 'J0510611'}[scope['kind']]
    assert packet['reporting_month'] == '2026-09'
    xml = packet['rows'][index]['physical_xml_candidates']
    assert xml == expected and set(absent).isdisjoint(xml)
    for tag in (*expected, *absent):
        forged = deepcopy(packet)
        cells = forged['rows'][index]['physical_xml_candidates']
        if tag in expected:
            del cells[tag]
        else:
            cells[tag] = 'UNSUPPORTED'
        del forged['packet_sha256']
        forged['packet_sha256'] = digest(forged)
        with pytest.raises(FormFieldError, match='current native evidence'):
            await verify_documented_personnel(db, packet=forged, **scope)
    assert not db.new and not db.dirty and not db.deleted


async def verify(db, **scope):
    before = await _rows(db, scope['company_id'], HISTORY)
    packet = await project_documented_personnel(db, **scope)
    assert packet['official_generation'] == 'BLOCKED' and packet['statutory_mapping_approved'] is False
    assert packet['official_rows_generated'] == 0 and packet['reporting_month'] == '2026-09'
    assert await verify_documented_personnel(db, packet=packet, **scope)
    forged = deepcopy(packet)
    if packet['rows']:
        forged['rows'][0]['values']['citizenship'] = 1 - packet['rows'][0]['values']['citizenship']
    else:
        forged['status'] = 'INTERNAL_CANDIDATES'
    del forged['packet_sha256']
    forged['packet_sha256'] = digest(forged)
    with pytest.raises(FormFieldError, match='current native evidence'):
        await verify_documented_personnel(db, packet=forged, **scope)
    assert not db.new and not db.dirty and not db.deleted
    assert before == await _rows(db, scope['company_id'], HISTORY)
    return packet


@pytest.mark.parametrize('peers', [False, True])
async def test_d1_native_usc_one_or_two_contracts_and_missing_fact(personnel_engine, peers):
    async with AsyncSession(personnel_engine, expire_on_commit=False) as db:
        c = await seed_month(db, peers=peers)
        c.employee.tax_number = '0012345678'
        c.company.edrpou = '12345678'
        for kind, value in [('citizenship', True), ('gender', 'Ж')]:
            values = body(request_key='SYNTHETIC-' + kind, fact_kind=kind, value=value)
            await review(db, c, await create(db, c, values))
        for contract, calculation in zip(c.contracts, c.calculations, strict=True):
            day = contract.start_date
            event = EmploymentEvent(company_id=c.company.id, employment_contract_id=contract.id, event_type='hire',
                effective_date=day, order_date=day, order_number='SYNTHETIC hire ' + str(contract.id),
                reason='SYNTHETIC persisted hire source', request_key='SYNTHETIC-hire-' + str(contract.id),
                before_state={}, after_state={}, request_payload={}, created_by=c.creator.id)
            db.add(event)
            await db.flush()
            await assess(db, c, calculation)
            for kind in ('nonfixed_work_time', 'new_workplace'):
                values = body(request_key=f'SYNTHETIC-{kind}-{contract.id}', fact_kind=kind, value=False,
                              employment_contract_id=contract.id)
                values['document']['document_kind'] = 'employment_order'
                if kind == 'new_workplace':
                    values['employment_event_id'] = event.id
                await review(db, c, await create(db, c, values))
        await db.commit()
        scope = dict(company_id=c.company.id, kind='d1', payroll_period_id=c.period.id)
        packet = await verify(db, **scope)
        rows = packet['rows']
        assert len(rows) == len(c.contracts)
        assert sorted(row['values']['primary_employment'] for row in rows) == ([0, 1] if peers else [1])
        assert all(row['values']['insured_identity'] == '0012345678' for row in rows)
        assert all(row['values']['usc_accrued'] == ('440.00' if peers else '880.00') for row in rows)
        assert all(row['physical_xml_candidates']['T1RXXXXG101'] == '9' for row in rows)
        assert all('insured_category' in row['missing_required_fields'] for row in rows)
        await db.refresh(c.employee)
        assert c.employee.middle_name is None
        facts = await reviewed_facts(db, c.employee, c.period.start_date, c.period.end_date)
        assert facts['gender', None]['value'] == 'Ж'
        for i, row in enumerate(rows):
            proof = row['source_proof']
            contract = next(item for item in c.contracts if item.id == proof['employment_contract_id'])
            await db.refresh(contract)
            assert contract.employee_id == c.employee.id == proof['employee_id']
            calc, result, line, link = PayrollCalculation, PayrollStatutoryResult, PayrollStatutoryResultLine, PayrollStatutoryLineSource
            gross, base, contribution, start, end, source_id = (await db.execute(
                select(calc.gross_amount, line.base_amount, line.amount, link.income_effective_from,
                       link.income_effective_to, link.id).select_from(calc)
                .join(result, (result.company_id == calc.company_id) & (result.payroll_calculation_id == calc.id))
                .join(line, (line.company_id == calc.company_id) & (line.payroll_statutory_result_id == result.id))
                .join(link, (link.company_id == calc.company_id) & (link.statutory_line_id == line.id))
                .where(calc.company_id == c.company.id, calc.payroll_period_id == c.period.id,
                       calc.employment_contract_id == contract.id, calc.id == proof['payroll_calculation_id'],
                       line.component == 'unified_social_contribution'))).one()
            assert (start, end) == (c.period.start_date, c.period.end_date)
            assert [source_id] == proof['dated_source_ids']
            expected = {
                'T1RXXXXG5': str(int(facts['citizenship', None]['value'])),
                'T1RXXXXG7S': c.employee.tax_number,
                'T1RXXXXG101': str(start.month), 'T1RXXXXG102': str(start.year),
                'T1RXXXXG111S': c.employee.last_name, 'T1RXXXXG112S': c.employee.first_name,
                'T1RXXXXG16': format(gross, '.2f'), 'T1RXXXXG17': format(base, '.2f'),
                'T1RXXXXG20': format(contribution, '.2f'),
                'T1RXXXXG21': str(int(contract.employment_kind == 'primary')),
                'T1RXXXXG22': str(int(contract.work_arrangement == 'part_time')),
                'T1RXXXXG24': str(int(facts['new_workplace', contract.id]['value'])),
                'T1RXXXXG26': str(int(facts['nonfixed_work_time', contract.id]['value'])),
            }
            await exact_physical_cells(db, scope, packet, i, expected, (
                'T1RXXXXG6', 'T1RXXXXG8', 'T1RXXXXG9', 'T1RXXXXG113S', 'T1RXXXXG12', 'T1RXXXXG13',
                'T1RXXXXG14', 'T1RXXXXG15', 'T1RXXXXG18', 'T1RXXXXG19', 'T1RXXXXG23', 'T1RXXXXG25'))
        assert packet['controls']['native_usc_total'] == '880.00'
        assert packet['controls']['calculations_without_monetary_candidate'] == []
        with pytest.raises(FormFieldError, match='period not found'):
            await project_documented_personnel(db, **(scope | {'company_id': c.company.id + 100000}))


@pytest.mark.parametrize('workplace', [False, True])
async def test_d5_documented_hire_keeps_classifier_unapproved(personnel_engine, workplace):
    async with AsyncSession(personnel_engine, expire_on_commit=False) as db:
        f = await hr_setup(db)
        day = date(2026, 9, 1)
        contract = await hr_contract(db, f, start_date=day)
        c = SimpleNamespace(company=await db.get(Company, f['company']), creator=await db.get(User, f['actor']),
            contract=contract, employee=await db.get(Employee, contract.employee_id),
            reviewer=User(email='synthetic-' + uuid4().hex + '@example.invalid',
                          password_hash='SYNTHETIC', first_name='Independent', last_name='Reviewer', is_active=True))
        db.add(c.reviewer)
        c.employee.tax_number = '0012345678'
        await db.flush()
        event = await create_employment_event(db, company_id=c.company.id, contract_id=contract.id,
            data=hr_event('hire', day, 'SYNTHETIC-D5-PROJECTION-HIRE'), created_by=c.creator.id)
        position = await db.get(Position, contract.position_id)
        db.add(PayrollD5ProfessionalEvidence(company_id=c.company.id, employee_id=c.employee.id,
            employment_contract_id=contract.id, employment_event_id=event.id, position_id=position.id,
            effective_from=day, effective_to=None, documented_on=day, professional_name='SYNTHETIC profession',
            profession_code='2419.2', position_name=position.name, employment_category='primary',
            evidence_reference='SYNTHETIC actual profession source for candidate review',
            request_key='SYNTHETIC-D5-PROJECTION-EVIDENCE', created_by=c.creator.id))
        await db.flush()
        await review(db, c, await create(db, c))
        await db.commit()
        scope = dict(company_id=c.company.id, kind='d5', employment_event_id=event.id)
        with pytest.raises(PersonnelFactError, match='COMPLETE_NONOVERLAPPING'):
            await project_documented_personnel(db, **scope)
        values = body(request_key='SYNTHETIC-workplace', fact_kind='new_workplace', value=workplace,
            workplace_created_on=day if workplace else None, valid_from=day, valid_to=day,
            employment_contract_id=contract.id, employment_event_id=event.id)
        values['document'].update(document_kind='workplace_record', issued_on=day, received_on=day)
        await review(db, c, await create(db, c, values))
        await db.commit()
        packet = await verify(db, **scope)
        row, = packet['rows']
        xml = row['physical_xml_candidates']
        assert xml['T1RXXXXG101D'] == '01092026' and xml['T1RXXXXG14S'] == '2419.2'
        assert xml['T1RXXXXG92S'] == c.employee.first_name
        assert xml.get('T1RXXXXG18D') == ('01092026' if workplace else None)
        assert 'D5_DATED_PROFESSION_CLASSIFIER_APPROVAL' in row['unresolved_dependencies']
        for entity in (event, contract, c.employee):
            await db.refresh(entity)
        assert c.employee.middle_name is None
        facts = await reviewed_facts(db, c.employee, event.effective_date, event.effective_date)
        profession = (await db.scalars(select(PayrollD5ProfessionalEvidence).where(
            PayrollD5ProfessionalEvidence.company_id == c.company.id,
            PayrollD5ProfessionalEvidence.employee_id == c.employee.id,
            PayrollD5ProfessionalEvidence.employment_contract_id == contract.id,
            PayrollD5ProfessionalEvidence.employment_event_id == event.id))).one()
        assert profession.id == row['source_proof']['professional_evidence_id']
        assert profession.employment_category == contract.employment_kind == 'primary'
        assert event.event_type == 'hire' and event.effective_date == day
        expected = {
            'T1RXXXXG5': str(int(facts['citizenship', None]['value'])), 'T1RXXXXG7': '1',
            'T1RXXXXG8S': c.employee.tax_number,
            'T1RXXXXG91S': c.employee.last_name, 'T1RXXXXG92S': c.employee.first_name,
            'T1RXXXXG101D': event.effective_date.strftime('%d%m%Y'), 'T1RXXXXG12': '0',
            'T1RXXXXG13S': profession.professional_name, 'T1RXXXXG14S': profession.profession_code,
            'T1RXXXXG15S': profession.position_name, 'T1RXXXXG16S': event.order_number,
        }
        absent = ['T1RXXXXG6', 'T1RXXXXG93S', 'T1RXXXXG102D', 'T1RXXXXG11', 'T1RXXXXG17S',
                  'T1RXXXXG19S', 'T1RXXXXG20']
        fact = facts['new_workplace', contract.id]
        assert fact['value'] is workplace
        if workplace:
            expected['T1RXXXXG18D'] = date.fromisoformat(fact['workplace_created_on']).strftime('%d%m%Y')
        else:
            absent.append('T1RXXXXG18D')
        await exact_physical_cells(db, scope, packet, 0, expected, absent)


@pytest.mark.parametrize('mode', ['applies', 'not_applicable', 'missing_code'])
async def test_d6_reviewed_coverage_with_optional_documented_basis(personnel_engine, mode):
    async with AsyncSession(personnel_engine, expire_on_commit=False) as db:
        company, creator, contract, calc, *_ = await seed(db)
        c = SimpleNamespace(company=company, creator=creator, contract=contract,
            employee=await db.get(Employee, contract.employee_id),
            reviewer=SimpleNamespace(id=await reviewer_id(db, company, creator)))
        c.employee.tax_number = '0012345678'
        await db.flush()
        data = d6_request(contract, calc, 'SYNTHETIC-D6-PROJECTION', applies=mode != 'not_applicable')
        if mode == 'applies':
            data.intervals[0].basis_code_candidate = 'ЗПЗ013А1'
        evidence = await create_evidence(db, company_id=company.id, actor_id=creator.id, data=data)
        await approve_d6(db, company, c.reviewer.id, evidence)
        await db.commit()
        scope = dict(company_id=company.id, kind='d6', payroll_period_id=calc.payroll_period_id)
        if mode != 'not_applicable':
            with pytest.raises(PersonnelFactError, match='COMPLETE_NONOVERLAPPING'):
                await project_documented_personnel(db, **scope)
            await review(db, c, await create(db, c))
            await db.commit()
        packet = await verify(db, **scope)
        if mode == 'not_applicable':
            assert not packet['rows'] and packet['status'] == 'REVIEWED_NOT_APPLICABLE'
        else:
            row, = packet['rows']
            assert row['values']['citizenship'] == 0
            assert row['source_proof']['evidence_id'] == evidence.id
            await db.refresh(evidence)
            await db.refresh(c.employee)
            assert c.employee.middle_name is None
            interval, = evidence.payload['intervals']
            start, end = date.fromisoformat(interval['start_date']), date.fromisoformat(interval['end_date'])
            facts = await reviewed_facts(db, c.employee, start, end)
            assert interval['unit'] == 'days' and (start, end) == (date(2026, 9, 1), date(2026, 9, 30))
            expected = {
                'T1RXXXXG5': str(int(facts['citizenship', None]['value'])), 'T1RXXXXG6S': c.employee.tax_number,
                'T1RXXXXG81S': c.employee.last_name, 'T1RXXXXG82S': c.employee.first_name,
                'T1RXXXXG9': str(start.day), 'T1RXXXXG10': str(end.day),
                'T1RXXXXG11': str(interval['quantity']), 'T1RXXXXG131': str(interval['normal_quantity']),
            }
            absent = ['T1RXXXXG83S', 'T1RXXXXG121', 'T1RXXXXG122', 'T1RXXXXG132', 'T1RXXXXG133',
                      'T1RXXXXG14S', 'T1RXXXXG15D', 'T1RXXXXG16', 'T1RXXXXG17']
            if mode == 'applies':
                expected['T1RXXXXG7S'] = interval['basis_code_candidate']
            else:
                assert interval.get('basis_code_candidate') is None
                absent.append('T1RXXXXG7S')
            await exact_physical_cells(db, scope, packet, 0, expected, absent)
            if mode == 'applies':
                assert row['checks'] == 'FULL_ROW_CONTRACT_CHECKED'
                assert row['physical_xml_candidates']['T1RXXXXG7S'] == 'ЗПЗ013А1'
            else:
                assert 'special_service_code' in row['missing_required_fields']
                assert row['checks'] == 'PARTIAL_CELLS_ONLY'
