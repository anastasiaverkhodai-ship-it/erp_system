"""Actual peer insurance calculations support a separate internal-job average."""
import os
from copy import deepcopy
from datetime import date,datetime,UTC
from decimal import Decimal as D
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from test_employee_foundation import employee_engine
from test_payroll_insurance_evidence import insurance_setup
from test_payroll_short_insurance_earnings_postgresql import document
from app.models.employment_contract import EmploymentContract
from app.models.employee_salary_rate import EmployeeSalaryRate
from app.models.leave_request import LeaveRequest
from app.models.payroll_opening import PayrollEarningsHistory
from app.schemas.payroll_insurance_evidence import InsuranceEvidenceCreate
from app.schemas.payroll_opening import PayrollEarningsHistoryInput
from app.services.payroll_opening_service import import_earnings_history
from app.services.payroll_insurance_evidence_service import create_insurance_evidence,review_insurance_evidence
from app.services.payroll_sick_history_service import calculate_sick_from_history
from app.services.payroll_sick_leave_service import PayrollSickLeaveDerivationError
from app.services.payroll_internal_sick_salary_service import validate_internal_salary_snapshot
pytestmark=[pytest.mark.asyncio,pytest.mark.skipif(os.getenv('RUN_POSTGRES_E2E')!='1',reason='Isolated PostgreSQL required')]

async def internal_setup(db, *, excluded=False, primary_calculated=True, salary=D('15220')):
    company,user,primary,leave,reviewer,_,evidence=await insurance_setup(db)
    primary.employment_kind='primary'
    await review_insurance_evidence(db,company_id=company.id,evidence_id=evidence.id,reviewed_by=reviewer.id,approved=True)
    primary_result=None
    if primary_calculated:
        primary_result=await calculate_sick_from_history(db,company_id=company.id,leave_request_id=leave.id,
            insurance_evidence_id=evidence.id,calculated_by=user.id)
    secondary=EmploymentContract(company_id=company.id,employee_id=primary.employee_id,contract_number='SYNTHETIC internal salary',
        contract_type='standard',work_arrangement='part_time',employment_kind='internal_secondary',
        start_date=date(2025,1,1) if excluded else leave.start_date,status='active',created_by=user.id)
    db.add(secondary);await db.flush()
    rate=EmployeeSalaryRate(company_id=company.id,employment_contract_id=secondary.id,rate_type='monthly',amount=salary,
        currency_code='UAH',effective_from=secondary.start_date,created_by=user.id)
    own_leave=LeaveRequest(company_id=company.id,employment_contract_id=secondary.id,leave_type='sick',
        start_date=leave.start_date,end_date=leave.end_date,status='approved',requested_by=user.id,
        approved_by=user.id,approved_at=datetime.now(UTC))
    db.add_all([rate,own_leave]);await db.flush()
    if excluded:
        histories=list((await db.scalars(select(PayrollEarningsHistory).where(PayrollEarningsHistory.employment_contract_id==primary.id))).all())
        for h in histories:
            await import_earnings_history(db,company_id=company.id,contract_id=secondary.id,created_by=user.id,
                data=PayrollEarningsHistoryInput(month=h.month,cutover_date=date(2026,9,1),gross_amount=0,
                    vacation_earnings=0,sick_earnings=0,vacation_days=0,sick_days=0,source_reference='SYNTHETIC excluded reference payroll'))
        values={name:getattr(evidence,name) for name in InsuranceEvidenceCreate.model_fields}
        values.update(request_key='internal-excluded',excluded_reference=dict(employment_contract_id=secondary.id,
            start='2025-09-01',end='2026-08-31',exclusions=[dict(start='2025-09-01',end='2026-08-31',
            reason='unpaid_leave',document=document(leave.start_date))]))
        evidence=await create_insurance_evidence(db,company_id=company.id,data=InsuranceEvidenceCreate(**values),created_by=user.id)
        await review_insurance_evidence(db,company_id=company.id,evidence_id=evidence.id,reviewed_by=reviewer.id,approved=True)
    args=dict(company_id=company.id,leave_request_id=own_leave.id,insurance_evidence_id=evidence.id,calculated_by=user.id)
    return company,user,primary,secondary,rate,own_leave,primary_result,args

@pytest.mark.parametrize('excluded',[False,True])
async def test_internal_salary_uses_separate_actual_peer_average(employee_engine,excluded):
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        company,user,primary,secondary,rate,leave,peer,args=await internal_setup(db,excluded=excluded)
        row=await calculate_sick_from_history(db,**args)
        assert row.daily_benefit_amount==500 and row.sick_pay_amount==3500
        assert peer.daily_benefit_amount==80 and peer.sick_pay_amount==560
        snap=row.insurance_assessment['internal_salary_basis']
        assert D(snap['combined_average'])==580
        assert snap['other_jobs'][0]['calculation_id']==peer.id
        assert snap['other_jobs'][0]['contract_id']==primary.id
        assert (await calculate_sick_from_history(db,**args)).id==row.id
        rate.amount=30440;await db.flush()
        continued=LeaveRequest(company_id=company.id,employment_contract_id=secondary.id,leave_type='sick',
            start_date=date(2026,10,5),end_date=date(2026,10,9),status='approved',requested_by=user.id,
            approved_by=user.id,approved_at=datetime.now(UTC))
        db.add(continued);await db.flush()
        later=await calculate_sick_from_history(db,**dict(args,leave_request_id=continued.id))
        assert later.daily_benefit_amount==500 and later.employer_amount==0 and later.insurer_amount==2500
        assert later.insurance_assessment['internal_salary_basis']==snap
        company_id=company.id;await db.rollback()
        from app.models.company import Company
        assert await db.get(Company,company_id) is None

@pytest.mark.parametrize('problem',['missing_peer','high_average','incompatible_case','untracked_external_job'])
async def test_internal_salary_requires_complete_compatible_peer_evidence(employee_engine,problem):
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        company,user,primary,secondary,rate,leave,peer,args=await internal_setup(db,
            primary_calculated=problem!='missing_peer',salary=D('180000') if problem=='high_average' else D('15220'))
        if problem=='incompatible_case':peer.rule_code='UNVERIFIED'
        if problem=='untracked_external_job':
            db.add(EmploymentContract(company_id=company.id,employee_id=primary.employee_id,contract_number='SYNTHETIC external',
                contract_type='standard',work_arrangement='part_time',employment_kind='external_secondary',
                start_date=date(2025,1,1),status='active',created_by=user.id))
        await db.flush()
        with pytest.raises(PayrollSickLeaveDerivationError):
            await calculate_sick_from_history(db,**args)

async def test_internal_salary_snapshot_rejects_missing_or_tampered_frozen_sources(employee_engine):
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        company,user,primary,secondary,rate,leave,peer,args=await internal_setup(db)
        row=await calculate_sick_from_history(db,**args)
        basis=dict(eligible_earnings=row.eligible_earnings,eligible_days=row.eligible_days,limit_reference_end=date(2026,8,31))
        original=row.insurance_assessment['internal_salary_basis']
        for defect in ('missing','amount','duplicate','wrong_contract'):
            snapshot=deepcopy(original)
            if defect=='missing':snapshot=None
            if defect=='amount':snapshot['other_jobs'][0]['eligible_earnings']='1'
            if defect=='duplicate':snapshot['other_jobs'].append(deepcopy(snapshot['other_jobs'][0]))
            if defect=='wrong_contract':snapshot['contract_id']=primary.id
            with pytest.raises(PayrollSickLeaveDerivationError):
                validate_internal_salary_snapshot(snapshot,basis=basis,contract_id=secondary.id,case_start=leave.start_date)
