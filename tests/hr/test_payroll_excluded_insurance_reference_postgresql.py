"""Synthetic absence evidence; actual PostgreSQL derivation and guard checks."""
import os
from datetime import date
from decimal import Decimal as D
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from test_employee_foundation import employee_engine
from test_payroll_insurance_evidence import insurance_setup
from test_payroll_external_insurance_postgresql import external_setup
from test_payroll_short_insurance_earnings_postgresql import document
from test_payroll_sick_child_care import care_payload
from app.models.employee_salary_rate import EmployeeSalaryRate
from app.models.payroll_opening import PayrollEarningsHistory
from app.schemas.payroll_insurance_evidence import InsuranceEvidenceCreate
from app.services.payroll_insurance_evidence_service import create_insurance_evidence, review_insurance_evidence, PayrollInsuranceEvidenceError
from app.services.payroll_sick_history_service import calculate_sick_from_history
from app.services.payroll_average_history_service import PayrollAverageHistoryError
pytestmark=[pytest.mark.asyncio,pytest.mark.skipif(os.getenv('RUN_POSTGRES_E2E')!='1',reason='Isolated PostgreSQL required')]

async def excluded_setup(db, *, external=False, child=False):
    if external:
        company,user,contract,leave,reviewer,_,old=await external_setup(db,child=child)
    else:
        company,user,contract,leave,reviewer,_,old=await insurance_setup(db,child_care=care_payload() if child else None)
    contract.work_arrangement='full_time'
    histories=list((await db.scalars(select(PayrollEarningsHistory).where(PayrollEarningsHistory.company_id==company.id,
        PayrollEarningsHistory.employment_contract_id==contract.id).order_by(PayrollEarningsHistory.month))).all())
    for h in histories:
        h.sick_earnings=0;h.sick_days=0
    db.add(EmployeeSalaryRate(company_id=company.id,employment_contract_id=contract.id,rate_type='monthly',
        amount=D('30440'),currency_code='UAH',effective_from=contract.start_date,created_by=user.id))
    await db.flush()
    values={name:getattr(old,name) for name in InsuranceEvidenceCreate.model_fields}
    values.update(request_key='excluded-reference',excluded_reference=dict(employment_contract_id=contract.id,
        start='2025-09-01',end='2026-08-31',exclusions=[dict(start='2025-09-01',end='2026-08-31',
        reason='unpaid_leave',document=document(leave.start_date))]))
    if external:
        from copy import deepcopy
        values['external_employment']=deepcopy(values['external_employment'])
        values['external_employment']['certificates'][0].update(case_average_daily='1000',case_average_document=document(leave.start_date))
    return company,user,contract,leave,reviewer,values,histories

@pytest.mark.parametrize('external,child',[(False,False),(False,True),(True,False),(True,True)])
async def test_completed_excluded_reference_uses_actual_salary(employee_engine,external,child):
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        company,user,contract,leave,reviewer,values,histories=await excluded_setup(db,external=external,child=child)
        evidence=await create_insurance_evidence(db,company_id=company.id,data=InsuranceEvidenceCreate(**values),created_by=user.id)
        await review_insurance_evidence(db,company_id=company.id,evidence_id=evidence.id,reviewed_by=reviewer.id,approved=True)
        args=dict(company_id=company.id,leave_request_id=leave.id,insurance_evidence_id=evidence.id,calculated_by=user.id)
        row=await calculate_sick_from_history(db,**args)
        assert row.daily_benefit_amount==1000 and row.sick_pay_amount==7000
        assert row.employer_amount==(0 if child else 5000)
        assert row.reference_period_start==date(2025,9,1) and row.reference_period_end==date(2026,8,31)
        assert row.eligible_days==D('30.44') and row.eligible_earnings==30440
        assert row.insurance_assessment['excluded_reference']==evidence.excluded_reference
        assert (await calculate_sick_from_history(db,**args)).id==row.id
        from app.services.payroll_sick_leave_service import list_sick_leave_calculation_sources
        sources=await list_sick_leave_calculation_sources(db,company_id=company.id,sick_leave_calculation_id=row.id)
        assert {s.source_id for s in sources if s.source_type=='earnings_history'}=={h.id for h in histories}
        company_id=company.id
        await db.rollback()
        from app.models.company import Company
        assert await db.get(Company,company_id) is None

@pytest.mark.parametrize('problem',['gap','wrong_contract','wrong_window','positive_earnings','eligible_days','missing_month','missing_proof'])
async def test_incomplete_or_conflicting_exclusion_cannot_substitute_salary(employee_engine,problem):
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        company,user,contract,leave,reviewer,values,histories=await excluded_setup(db)
        if problem=='gap':values['excluded_reference']['exclusions'][0]['start']='2025-09-02'
        if problem=='wrong_contract':values['excluded_reference']['employment_contract_id']+=100000
        if problem=='wrong_window':
            values['excluded_reference']['start']='2025-10-01';values['excluded_reference']['exclusions'][0]['start']='2025-10-01'
        if problem=='positive_earnings':histories[0].sick_earnings=100;histories[0].sick_days=1
        if problem=='eligible_days':histories[0].sick_days=1
        if problem=='missing_month':await db.delete(histories[0])
        if problem=='missing_proof':values['excluded_reference']=None
        await db.flush()
        with pytest.raises((ValueError,PayrollInsuranceEvidenceError,PayrollAverageHistoryError)):
            evidence=await create_insurance_evidence(db,company_id=company.id,data=InsuranceEvidenceCreate(**values),created_by=user.id)
            await review_insurance_evidence(db,company_id=company.id,evidence_id=evidence.id,reviewed_by=reviewer.id,approved=True)
            await calculate_sick_from_history(db,company_id=company.id,leave_request_id=leave.id,insurance_evidence_id=evidence.id,calculated_by=user.id)
        from sqlalchemy import func
        from app.models.payroll_sick_leave import PayrollSickLeaveCalculation
        assert await db.scalar(select(func.count()).select_from(PayrollSickLeaveCalculation))==0

from payroll_migrated_evidence_fixtures import migrated_evidence_engine

@pytest.mark.parametrize('migrated_evidence_engine',['short_insurance'],indirect=True)
async def test_excluded_reference_runtime_review_freeze_and_rollback(migrated_evidence_engine):
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError
    # Prepare zero-valued synthetic history through the real import service.
    # Do not UPDATE protected imported rows or widen the runtime role's ACL.
    from unittest.mock import patch
    from test_payroll_average_history import seed
    original_import = seed.__globals__['import_earnings_history']
    async def import_zero_history(db, **kwargs):
        kwargs['data'] = kwargs['data'].model_copy(update={'sick_earnings': D(0), 'sick_days': 0})
        return await original_import(db, **kwargs)
    async with AsyncSession(migrated_evidence_engine,expire_on_commit=False) as db:
        with patch.dict(seed.__globals__, {'import_earnings_history': import_zero_history}):
            company,user,contract,leave,reviewer,values,_=await excluded_setup(db)
        company_id=company.id
        assert await db.scalar(text('SELECT current_user'))=='erp_user'
        evidence=await create_insurance_evidence(db,company_id=company.id,data=InsuranceEvidenceCreate(**values),created_by=user.id)
        await review_insurance_evidence(db,company_id=company.id,evidence_id=evidence.id,reviewed_by=reviewer.id,approved=True)
        row=await calculate_sick_from_history(db,company_id=company.id,leave_request_id=leave.id,insurance_evidence_id=evidence.id,calculated_by=user.id)
        assert row.sick_pay_amount==7000
        with pytest.raises(DBAPIError,match='permission denied'):
            async with db.begin_nested():
                await db.execute(text('UPDATE payroll_insurance_evidence SET excluded_reference=NULL WHERE id=:id'),{'id':evidence.id})
        # Use a column the runtime reviewer may update to reach the trigger.
        with pytest.raises(DBAPIError,match='Reviewed excluded reference is immutable'):
            async with db.begin_nested():
                await db.execute(text('UPDATE payroll_insurance_evidence SET reviewed_at=now() WHERE id=:id'),{'id':evidence.id})
        await db.rollback()
        assert await db.scalar(text('SELECT count(*) FROM companies WHERE id=:id'),{'id':company_id})==0

async def test_excluded_reference_continuation_and_correction_preserve_original(employee_engine):
    from app.models.leave_request import LeaveRequest
    from datetime import datetime,UTC
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        company,user,contract,leave,reviewer,values,_=await excluded_setup(db)
        evidence=await create_insurance_evidence(db,company_id=company.id,data=InsuranceEvidenceCreate(**values),created_by=user.id)
        await review_insurance_evidence(db,company_id=company.id,evidence_id=evidence.id,reviewed_by=reviewer.id,approved=True)
        args=dict(company_id=company.id,leave_request_id=leave.id,insurance_evidence_id=evidence.id,calculated_by=user.id)
        original=await calculate_sick_from_history(db,**args)
        rate=await db.scalar(select(EmployeeSalaryRate).where(EmployeeSalaryRate.employment_contract_id==contract.id))
        rate.amount=15220;await db.flush()
        values['request_key']='corrected-excluded-reference'
        corrected=await create_insurance_evidence(db,company_id=company.id,data=InsuranceEvidenceCreate(**values),created_by=user.id)
        await review_insurance_evidence(db,company_id=company.id,evidence_id=corrected.id,reviewed_by=reviewer.id,approved=True)
        preview,sources=await calculate_sick_from_history(db,**dict(args,insurance_evidence_id=corrected.id),_preview_replacement_of=original.id)
        assert preview.sick_pay_amount==3500 and original.sick_pay_amount==7000
        assert sources
        continuation=LeaveRequest(company_id=company.id,employment_contract_id=contract.id,leave_type='sick',
            start_date=date(2026,10,5),end_date=date(2026,10,9),status='approved',requested_by=user.id,
            approved_by=user.id,approved_at=datetime.now(UTC))
        db.add(continuation);await db.flush()
        row=await calculate_sick_from_history(db,**dict(args,leave_request_id=continuation.id))
        assert row.daily_benefit_amount==1000 and row.insurer_amount==5000 and row.employer_amount==0
        assert row.insurance_assessment['excluded_reference']==original.insurance_assessment['excluded_reference']
