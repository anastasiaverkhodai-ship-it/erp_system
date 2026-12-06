"""Documented absence of a salary rate; synthetic proof on real PostgreSQL."""
import os
from datetime import date,datetime,UTC
from decimal import Decimal as D
from uuid import uuid4
import pytest
from sqlalchemy import select,text
from sqlalchemy.ext.asyncio import AsyncSession
from test_employee_foundation import employee_engine
from test_payroll_vacation_postgresql import _seed_identity
from test_payroll_short_insurance_earnings_postgresql import document
from app.models.user import User
from app.models.leave_request import LeaveRequest
from app.models.employee_salary_rate import EmployeeSalaryRate
from app.schemas.payroll_insurance_evidence import InsuranceEvidenceCreate
from app.services.payroll_insurance_evidence_service import create_insurance_evidence,review_insurance_evidence,PayrollInsuranceEvidenceError
from app.services.payroll_sick_history_service import calculate_sick_from_history
from app.services.payroll_sick_leave_service import list_sick_leave_calculation_sources
pytestmark=[pytest.mark.asyncio,pytest.mark.skipif(os.getenv('RUN_POSTGRES_E2E')!='1',reason='Isolated PostgreSQL required')]

async def minimum_setup(db, *, fraction='1'):
    company,user,employee,contract=await _seed_identity(db)
    contract.start_date=date(2026,9,28);contract.employment_kind='primary'
    contract.work_arrangement='full_time' if fraction=='1' else 'part_time'
    reviewer=User(email=f'minimum-reviewer-{uuid4().hex}@example.test',password_hash='test-only',first_name='Test',last_name='Reviewer',is_active=True)
    leave=LeaveRequest(company_id=company.id,employment_contract_id=contract.id,leave_type='sick',
        start_date=date(2026,9,28),end_date=date(2026,10,4),status='approved',requested_by=user.id,
        approved_by=user.id,approved_at=datetime.now(UTC))
    db.add_all([reviewer,leave]);await db.flush()
    packet=dict(employment_contract_id=contract.id,reason='salary_rate_not_established',effective_from='2026-09-28',
        work_fraction=fraction,salary_policy_document=document(leave.start_date),work_fraction_document=document(leave.start_date))
    values=dict(employee_id=employee.id,case_start=leave.start_date,total_service_months=120,recent_service_months=12,
        document_reference='SYNTHETIC service extract',issued_on=leave.start_date,request_key='minimum-evidence',minimum_salary=packet)
    return company,user,contract,reviewer,leave,values

@pytest.mark.parametrize('fraction,daily',[('1',D('284.07')),('0.5',D('142.03'))])
async def test_minimum_salary_requires_review_and_preserves_real_basis(employee_engine,fraction,daily):
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        company,user,contract,reviewer,leave,values=await minimum_setup(db,fraction=fraction)
        evidence=await create_insurance_evidence(db,company_id=company.id,data=InsuranceEvidenceCreate(**values),created_by=user.id)
        args=dict(company_id=company.id,leave_request_id=leave.id,insurance_evidence_id=evidence.id,calculated_by=user.id)
        with pytest.raises(PayrollInsuranceEvidenceError,match='Verified'):
            await calculate_sick_from_history(db,**args)
        await review_insurance_evidence(db,company_id=company.id,evidence_id=evidence.id,reviewed_by=reviewer.id,approved=True)
        row=await calculate_sick_from_history(db,**args)
        assert row.daily_benefit_amount==daily and row.sick_pay_amount==daily*7
        assert row.eligible_earnings==D('8647')*D(fraction) and row.eligible_days==D('30.44')
        assert row.insurance_assessment['basis_method']=='first_day_minimum_wage'
        sources=await list_sick_leave_calculation_sources(db,company_id=company.id,sick_leave_calculation_id=row.id)
        source=next(x for x in sources if x.source_type=='replacement_minimum_wage_evidence')
        assert source.source_id==evidence.id and source.earnings_amount==row.eligible_earnings
        assert (await calculate_sick_from_history(db,**args)).id==row.id
        company_id=company.id;await db.rollback()
        assert await db.scalar(text('SELECT count(*) FROM companies WHERE id=:id'),{'id':company_id})==0

@pytest.mark.parametrize('problem',['existing_rate','wrong_contract','wrong_fraction','expired','future_document','missing_document'])
async def test_minimum_salary_cannot_replace_missing_or_conflicting_proof(employee_engine,problem):
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        company,user,contract,reviewer,leave,values=await minimum_setup(db)
        packet=values['minimum_salary']
        if problem=='existing_rate':
            db.add(EmployeeSalaryRate(company_id=company.id,employment_contract_id=contract.id,rate_type='monthly',amount=10000,
                currency_code='UAH',effective_from=contract.start_date,created_by=user.id));await db.flush()
        if problem=='wrong_contract':packet['employment_contract_id']+=100000
        if problem=='wrong_fraction':packet['work_fraction']='0.5'
        if problem=='expired':packet['effective_from']='2026-09-01';packet['effective_to']='2026-09-27'
        if problem=='future_document':packet['salary_policy_document']['issued_on']='2026-09-29'
        if problem=='missing_document':packet.pop('salary_policy_document')
        with pytest.raises(ValueError):
            await create_insurance_evidence(db,company_id=company.id,data=InsuranceEvidenceCreate(**values),created_by=user.id)

from payroll_migrated_evidence_fixtures import migrated_evidence_engine
@pytest.mark.parametrize('migrated_evidence_engine',['short_insurance'],indirect=True)
async def test_minimum_salary_runtime_schema_and_review_freeze(migrated_evidence_engine):
    from sqlalchemy.exc import DBAPIError
    async with AsyncSession(migrated_evidence_engine,expire_on_commit=False) as db:
        company,user,contract,reviewer,leave,values=await minimum_setup(db)
        company_id=company.id
        assert await db.scalar(text('SELECT current_user'))=='erp_user'
        evidence=await create_insurance_evidence(db,company_id=company.id,data=InsuranceEvidenceCreate(**values),created_by=user.id)
        await review_insurance_evidence(db,company_id=company.id,evidence_id=evidence.id,reviewed_by=reviewer.id,approved=True)
        row=await calculate_sick_from_history(db,company_id=company.id,leave_request_id=leave.id,insurance_evidence_id=evidence.id,calculated_by=user.id)
        assert row.sick_pay_amount==D('1988.49')
        with pytest.raises(DBAPIError,match='permission denied'):
            async with db.begin_nested():
                await db.execute(text('UPDATE payroll_sick_leave_calculations SET sick_pay_amount=1 WHERE id=:id'),{'id':row.id})
        with pytest.raises(DBAPIError,match='Reviewed minimum salary is immutable'):
            async with db.begin_nested():
                await db.execute(text('UPDATE payroll_insurance_evidence SET reviewed_at=now() WHERE id=:id'),{'id':evidence.id})
        await db.rollback()
        assert await db.scalar(text('SELECT count(*) FROM companies WHERE id=:id'),{'id':company_id})==0

@pytest.mark.parametrize('period,external,child',[
    ('short',False,False),('short',True,True),
    ('completed',False,False),('completed',False,True),('completed',True,False),('completed',True,True)])
async def test_minimum_salary_excluded_period_and_continuation(employee_engine,period,external,child):
    from sqlalchemy import delete
    from datetime import timedelta
    from test_payroll_excluded_insurance_reference_postgresql import excluded_setup
    from test_payroll_short_insurance_earnings_postgresql import short_setup
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        if period=='completed':
            company,user,contract,leave,reviewer,values,_=await excluded_setup(db,external=external,child=child)
            reviewer_id=reviewer.id
        else:
            company,user,contract,leave,reviewer_id,values,_=await short_setup(db,external=external,child=child)
            contract.work_arrangement='full_time'
            packet=values['short_earnings']
            for entry in packet['periods']:entry['contribution_bearing_earnings']='0'
            packet['exclusions']=[dict(start=contract.start_date.isoformat(),end=(leave.start_date-timedelta(days=1)).isoformat(),reason='unpaid_leave',document=document(leave.start_date))]
        # Synthetic setup explicitly models a company whose policy has no salary
        # rate; deleting a real employee's rate is never part of the service.
        await db.execute(delete(EmployeeSalaryRate).where(EmployeeSalaryRate.employment_contract_id==contract.id))
        values.update(request_key='minimum-excluded',minimum_salary=dict(employment_contract_id=contract.id,
            reason='salary_rate_not_established',effective_from=contract.start_date.isoformat(),work_fraction='1',
            salary_policy_document=document(leave.start_date),work_fraction_document=document(leave.start_date)))
        if external:
            values['external_employment']['certificates'][0].update(case_average_daily='100',case_average_document=document(leave.start_date))
        await db.flush()
        evidence=await create_insurance_evidence(db,company_id=company.id,data=InsuranceEvidenceCreate(**values),created_by=user.id)
        await review_insurance_evidence(db,company_id=company.id,evidence_id=evidence.id,reviewed_by=reviewer_id,approved=True)
        args=dict(company_id=company.id,leave_request_id=leave.id,insurance_evidence_id=evidence.id,calculated_by=user.id)
        original=await calculate_sick_from_history(db,**args)
        assert original.daily_benefit_amount==D('284.07') and original.sick_pay_amount==D('1988.49')
        assert original.insurance_assessment['basis_method']=='documented_no_earnings_minimum_wage'
        assert original.employer_amount==(0 if child else D('1420.35'))
        assert (await calculate_sick_from_history(db,**args)).id==original.id
        continuation=LeaveRequest(company_id=company.id,employment_contract_id=contract.id,leave_type='sick',
            start_date=leave.end_date+timedelta(days=1),end_date=leave.end_date+timedelta(days=2),status='approved',
            requested_by=user.id,approved_by=user.id,approved_at=datetime.now(UTC))
        # Child-care documents cover a bounded episode; extend only ordinary
        # incapacity, whose continuation uses the original reviewed basis.
        if not child:
            db.add(continuation);await db.flush()
            row=await calculate_sick_from_history(db,**dict(args,leave_request_id=continuation.id))
            assert row.insurer_amount==D('568.14') and row.employer_amount==0
            assert row.insurance_assessment['minimum_salary']==original.insurance_assessment['minimum_salary']
        await db.rollback()
