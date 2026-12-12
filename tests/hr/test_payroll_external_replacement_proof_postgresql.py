"""Actual PostgreSQL payroll with fully synthetic external documents."""
from copy import deepcopy
from datetime import date, datetime, UTC
from decimal import Decimal as D
import os

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from test_employee_foundation import employee_engine
from test_payroll_external_replacement_proof import other_job
from test_payroll_sick_first_day import setup_first_day
from test_payroll_excluded_insurance_reference_postgresql import excluded_setup
from payroll_migrated_evidence_fixtures import migrated_evidence_engine
from app.models.employee import Employee
from app.models.leave_request import LeaveRequest
from app.models.payroll_sick_leave import PayrollSickLeaveCalculation as Sick
from app.schemas.payroll_insurance_evidence import InsuranceEvidenceCreate
from app.services.payroll_insurance_evidence_service import (
    create_insurance_evidence, review_insurance_evidence, PayrollInsuranceEvidenceError,
)
from app.services.payroll_sick_history_service import calculate_sick_from_history
from app.services.payroll_sick_leave_service import PayrollSickLeaveDerivationError as Error

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.getenv('RUN_POSTGRES_E2E') != '1', reason='Isolated PostgreSQL required')]


async def prepare(db, *, empty=False, issue=None):
    company, user, contract, _, leave, old = await setup_first_day(db)
    contract.employment_kind = 'external_secondary'
    employee = await db.get(Employee, contract.employee_id)
    employee.tax_number = '1234567890'
    await db.flush()
    packet = other_job(contract.id, empty=empty)
    certificate = packet['certificates'][0]
    if issue == 'predated':
        certificate['document']['issued_on'] = '2026-01-01'
    if issue == 'before_employment':
        certificate['employed_from'] = '2026-01-01'
    if issue == 'wrong_average':
        certificate['case_average_daily'] = '501.00'
    if issue == 'changed_identity':
        packet['insured_tax_number'] = certificate['insured_tax_number'] = '3333333333'
        certificate['case_month']['insured_tax_number'] = packet['insured_tax_number']
    values = {name: getattr(old, name) for name in InsuranceEvidenceCreate.model_fields}
    values.update(external_employment=packet, request_key='SYNTHETIC-external-replacement')
    evidence = await create_insurance_evidence(db, company_id=company.id,
        data=InsuranceEvidenceCreate(**values), created_by=user.id)
    args = dict(company_id=company.id, leave_request_id=leave.id,
                insurance_evidence_id=evidence.id, calculated_by=user.id)
    return company, user, contract, leave, old.reviewed_by, evidence, args, values


@pytest.mark.parametrize('empty', [False, True])
async def test_external_first_day_has_reviewed_sources_and_continuation_without_fabricated_months(employee_engine, empty):
    async with AsyncSession(employee_engine, expire_on_commit=False) as db:
        company, user, contract, leave, reviewer, evidence, args, values = await prepare(db, empty=empty)
        with pytest.raises(PayrollInsuranceEvidenceError, match='Verified'):
            await calculate_sick_from_history(db, **args)
        with pytest.raises(PayrollInsuranceEvidenceError, match='independent reviewer'):
            await review_insurance_evidence(db, company_id=company.id, evidence_id=evidence.id,
                reviewed_by=user.id, approved=True)
        await review_insurance_evidence(db, company_id=company.id, evidence_id=evidence.id,
            reviewed_by=reviewer, approved=True)
        original = await calculate_sick_from_history(db, **args)
        assert original.reference_period_start is None and original.daily_benefit_amount == D('1000')
        assert original.sick_pay_amount == D('7000')
        external = deepcopy(original.insurance_assessment['external_employment'])
        proof = external['monthly_basis'][0]['monthly_source_proof']
        assert len(proof['actual_months']) == (0 if empty else 12)
        assert proof['documented_first_day_employers'] == (['SYNTHETIC-MAIN'] if empty else [])
        assert proof['case_month_information'][0] == values['external_employment']['certificates'][0]['case_month']
        assert proof['normative_allocation'] == 'PENDING_NORMATIVE_DECISION'
        await db.commit()
        assert (await create_insurance_evidence(db, company_id=company.id,
            data=InsuranceEvidenceCreate(**values), created_by=user.id)).id == evidence.id
        changed = deepcopy(values)
        changed['external_employment']['certificates'][0]['case_month']['archive_reference'] += ' changed'
        with pytest.raises(PayrollInsuranceEvidenceError, match='different insurance evidence'):
            await create_insurance_evidence(db, company_id=company.id,
                data=InsuranceEvidenceCreate(**changed), created_by=user.id)
        continuation = LeaveRequest(company_id=company.id, employment_contract_id=contract.id,
            leave_type='sick', start_date=date(2026, 10, 5), end_date=date(2026, 10, 9), status='approved',
            requested_by=user.id, approved_by=user.id, approved_at=datetime.now(UTC))
        db.add(continuation)
        await db.flush()
        child = await calculate_sick_from_history(db, **dict(args, leave_request_id=continuation.id))
        assert child.insurer_amount == D('5000') and child.employer_amount == 0
        assert child.insurance_assessment['external_employment'] == external
        assert (await calculate_sick_from_history(db, **args)).id == original.id


@pytest.mark.parametrize('problem', ['predated', 'before_employment', 'wrong_average', 'changed_identity'])
async def test_invalid_employer_source_never_becomes_a_payable_result(employee_engine, problem):
    async with AsyncSession(employee_engine, expire_on_commit=False) as db:
        with pytest.raises((PayrollInsuranceEvidenceError, Error), match={
                'predated': 'predates', 'before_employment': 'predate', 'wrong_average': 'average differs',
                'changed_identity': 'does not match'}[problem]):
            company, _, _, _, reviewer, evidence, args, _ = await prepare(db,
                empty=problem == 'wrong_average', issue=problem)
            await review_insurance_evidence(db, company_id=company.id, evidence_id=evidence.id,
                reviewed_by=reviewer, approved=True)
            await calculate_sick_from_history(db, **args)
        assert await db.scalar(select(func.count()).select_from(Sick)) == 0


@pytest.mark.parametrize('problem', ['missing_month', 'short_month'])
async def test_actual_excluded_month_needs_other_job_coverage_despite_known_average(employee_engine, problem):
    async with AsyncSession(employee_engine, expire_on_commit=False) as db:
        company, user, _, leave, reviewer, values, _ = await excluded_setup(db, external=True)
        months = values['external_employment']['certificates'][0]['months']
        if problem == 'missing_month':
            months.pop(3)
        else:
            months[0]['covered_through'] = '2025-09-10'
        evidence = await create_insurance_evidence(db, company_id=company.id,
            data=InsuranceEvidenceCreate(**values), created_by=user.id)
        await review_insurance_evidence(db, company_id=company.id, evidence_id=evidence.id,
            reviewed_by=reviewer.id, approved=True)
        with pytest.raises(Error, match='every applicable excluded reference month'):
            await calculate_sick_from_history(db, company_id=company.id, leave_request_id=leave.id,
                insurance_evidence_id=evidence.id, calculated_by=user.id)
        assert await db.scalar(select(func.count()).select_from(Sick)) == 0


@pytest.mark.parametrize('months,percent,daily', [(24, 50, '2595.27'), (48, 60, '3114.32'), (72, 70, '3633.38')])
async def test_january_first_day_reconciles_real_reviewed_percentage_under_both_ceilings(employee_engine, months, percent, daily):
    async with AsyncSession(employee_engine, expire_on_commit=False) as db:
        company, user, _, _, leave, old = await setup_first_day(db, salary=D('158000'), hire=date(2026, 1, 1))
        leave.end_date = date(2026, 1, 31)
        await db.flush()
        values = {name: getattr(old, name) for name in InsuranceEvidenceCreate.model_fields}
        values.update(request_key='SYNTHETIC-new-service', total_service_months=months)
        evidence = await create_insurance_evidence(db, company_id=company.id,
            data=InsuranceEvidenceCreate(**values), created_by=user.id)
        await review_insurance_evidence(db, company_id=company.id, evidence_id=evidence.id,
            reviewed_by=old.reviewed_by, approved=True)
        row = await calculate_sick_from_history(db, company_id=company.id, leave_request_id=leave.id,
            insurance_evidence_id=evidence.id, calculated_by=user.id)
        assert row.benefit_percent == percent and row.daily_benefit_amount == D(daily)
        assert (row.employer_amount, row.insurer_amount) == (D(daily) * 5, D(daily) * 26)
        assert row.sick_pay_amount == D(daily) * 31 and row.reference_period_start is None
        await db.commit()


@pytest.mark.parametrize('salary,entitlement', [('170000', 'standard'), ('158000', 'veteran')])
async def test_material_january_difference_and_full_rate_stay_blocked(employee_engine, salary, entitlement):
    async with AsyncSession(employee_engine, expire_on_commit=False) as db:
        company, user, _, _, leave, old = await setup_first_day(db, salary=D(salary), hire=date(2026, 1, 1))
        values = {name: getattr(old, name) for name in InsuranceEvidenceCreate.model_fields}
        values.update(request_key='SYNTHETIC-reviewed-rate', total_service_months=24, entitlement=entitlement,
            entitlement_reference='SYNTHETIC documented entitlement' if entitlement == 'veteran' else None)
        evidence = await create_insurance_evidence(db, company_id=company.id,
            data=InsuranceEvidenceCreate(**values), created_by=user.id)
        await review_insurance_evidence(db, company_id=company.id, evidence_id=evidence.id,
            reviewed_by=old.reviewed_by, approved=True)
        with pytest.raises(Error, match='January'):
            await calculate_sick_from_history(db, company_id=company.id, leave_request_id=leave.id,
                insurance_evidence_id=evidence.id, calculated_by=user.id)
        assert await db.scalar(select(func.count()).select_from(Sick)) == 0


@pytest.mark.parametrize('migrated_evidence_engine', ['external_insurance'], indirect=True)
async def test_migrated_role_retains_case_month_proof_and_rolls_back(migrated_evidence_engine):
    from test_payroll_external_insurance_postgresql import external_setup
    async with AsyncSession(migrated_evidence_engine, expire_on_commit=False) as db:
        company, user, contract, leave, reviewer, values, _ = await external_setup(db)
        company_id = company.id
        assert await db.scalar(text('SELECT current_user')) == 'erp_user'
        values.update(request_key='SYNTHETIC-new-case-month', external_employment=other_job(contract.id))
        evidence = await create_insurance_evidence(db, company_id=company_id,
            data=InsuranceEvidenceCreate(**values), created_by=user.id)
        await review_insurance_evidence(db, company_id=company_id, evidence_id=evidence.id,
            reviewed_by=reviewer.id, approved=True)
        row = await calculate_sick_from_history(db, company_id=company_id, leave_request_id=leave.id,
            insurance_evidence_id=evidence.id, calculated_by=user.id)
        assert row.sick_pay_amount == D(560)
        packet = row.insurance_assessment['external_employment']['packet']
        assert packet['certificates'][0]['case_month']['amount'] == '12789.12'
        with pytest.raises(DBAPIError, match='Reviewed external-employment evidence is immutable'):
            async with db.begin_nested():
                await db.execute(text('UPDATE payroll_insurance_evidence SET reviewed_at=now() WHERE id=:id'),
                                 {'id': evidence.id})
        await db.rollback()
        assert await db.scalar(text('SELECT count(*) FROM companies WHERE id=:id'), {'id': company_id}) == 0
