"""Reviewed external wages feed actual PostgreSQL sick calculations."""
import os
from copy import deepcopy
from datetime import date
from decimal import Decimal as D
import pytest
from sqlalchemy import select,text
from sqlalchemy.ext.asyncio import AsyncSession
from test_employee_foundation import employee_engine
from test_payroll_insurance_evidence import insurance_setup
from test_payroll_external_insurance import external_payload
from test_payroll_sick_child_care import care_payload
from app.models.employee import Employee
from app.schemas.payroll_insurance_evidence import InsuranceEvidenceCreate
from app.services.payroll_insurance_evidence_service import create_insurance_evidence,review_insurance_evidence,PayrollInsuranceEvidenceError
from app.services.payroll_sick_history_service import calculate_sick_from_history
from app.services.payroll_sick_leave_service import PayrollSickLeaveDerivationError
pytestmark=[pytest.mark.asyncio,pytest.mark.skipif(os.getenv('RUN_POSTGRES_E2E')!='1',reason='Isolated PostgreSQL required')]


async def external_setup(db,*,child=False,source_kind='employer_certificate',start=None,end=None):
    care=care_payload() if child else None
    if care is not None and start is not None:
        care.update(care_start=start.isoformat(),care_end=end.isoformat())
    company,user,contract,leave,reviewer,data,_=await insurance_setup(db,child_care=care)
    if start is not None:
        leave.start_date=start;leave.end_date=end
    contract.employment_kind='external_secondary'
    employee=await db.get(Employee,contract.employee_id);employee.tax_number='1234567890'
    await db.flush()
    payload=external_payload(contract.id);payload['certificates'][0]['source_kind']=source_kind
    payload['case_start']=leave.start_date.isoformat()
    values=data.model_dump();values.update(case_start=leave.start_date,external_employment=payload,request_key='external-case')
    evidence=await create_insurance_evidence(db,company_id=company.id,data=InsuranceEvidenceCreate(**values),created_by=user.id)
    return company,user,contract,leave,reviewer,values,evidence


@pytest.mark.parametrize('child,source_kind',[(False,'employer_certificate'),(True,'employer_certificate'),(False,'pfu_individual_registry')])
async def test_reviewed_external_documents_preserve_separate_average(employee_engine,child,source_kind):
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        company,user,contract,leave,reviewer,values,evidence=await external_setup(db,child=child,source_kind=source_kind)
        args=dict(company_id=company.id,leave_request_id=leave.id,insurance_evidence_id=evidence.id,calculated_by=user.id)
        with pytest.raises(PayrollInsuranceEvidenceError,match='Verified'):
            await calculate_sick_from_history(db,**args)
        await review_insurance_evidence(db,company_id=company.id,evidence_id=evidence.id,reviewed_by=reviewer.id,approved=True)
        row=await calculate_sick_from_history(db,**args)
        assert row.daily_benefit_amount==80 and row.sick_pay_amount==560
        assert row.eligible_days==365 and row.eligible_earnings==29200
        assert (row.employer_amount,row.insurer_amount)==((0,560) if child else (400,160))
        assert len(row.insurance_assessment['external_employment']['monthly_basis'])==12
        assert (await calculate_sick_from_history(db,**args)).id==row.id


@pytest.mark.parametrize('problem',['missing_month','wrong_identity','wrong_contract','future_document','predated_document'])
async def test_bad_external_documents_cannot_produce_payable_calculation(employee_engine,problem):
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        company,user,contract,leave,reviewer,values,evidence=await external_setup(db)
        values['request_key']='invalid-external-case'
        packet=values['external_employment']
        if problem=='missing_month':packet['certificates'][0]['months'].pop()
        if problem=='wrong_identity':
            packet['insured_tax_number']='9876543210';packet['certificates'][0]['insured_tax_number']='9876543210'
        if problem=='wrong_contract':packet['employment_contract_id']+=100000
        if problem=='future_document':packet['certificates'][0]['document']['issued_on']='2026-09-29'
        if problem=='predated_document':packet['certificates'][0]['document']['issued_on']='2026-01-01'
        with pytest.raises((ValueError,PayrollInsuranceEvidenceError,PayrollSickLeaveDerivationError)):
            bad=await create_insurance_evidence(db,company_id=company.id,data=InsuranceEvidenceCreate(**values),created_by=user.id)
            await review_insurance_evidence(db,company_id=company.id,evidence_id=bad.id,reviewed_by=reviewer.id,approved=True)
            await calculate_sick_from_history(db,company_id=company.id,leave_request_id=leave.id,insurance_evidence_id=bad.id,calculated_by=user.id)
        assert await db.scalar(text('SELECT count(*) FROM payroll_sick_leave_calculations'))==0


async def test_external_cap_and_corrected_documents_preserve_original(employee_engine):
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        company,user,contract,leave,reviewer,values,evidence=await external_setup(db)
        await review_insurance_evidence(db,company_id=company.id,evidence_id=evidence.id,reviewed_by=reviewer.id,approved=True)
        args=dict(company_id=company.id,leave_request_id=leave.id,insurance_evidence_id=evidence.id,calculated_by=user.id)
        original=await calculate_sick_from_history(db,**args)
        values['request_key']='corrected-external-wages'
        for month in values['external_employment']['certificates'][0]['months']:
            month['contribution_bearing_earnings']='172000' if month['month'].startswith('2026') else '159000'
        corrected=await create_insurance_evidence(db,company_id=company.id,data=InsuranceEvidenceCreate(**values),created_by=user.id)
        await review_insurance_evidence(db,company_id=company.id,evidence_id=corrected.id,reviewed_by=reviewer.id,approved=True)
        replacement,sources=await calculate_sick_from_history(db,**dict(args,insurance_evidence_id=corrected.id),_preview_replacement_of=original.id)
        assert replacement.eligible_earnings==4*1000+8*940
        assert replacement.sick_pay_amount<original.sick_pay_amount==560
        assert sources and original.eligible_earnings==29200


from payroll_migrated_evidence_fixtures import migrated_evidence_engine

@pytest.mark.parametrize('migrated_evidence_engine',['external_insurance'],indirect=True)
async def test_external_on_current_schema_with_runtime_role_and_rollback(migrated_evidence_engine):
    from sqlalchemy.exc import DBAPIError
    async with AsyncSession(migrated_evidence_engine,expire_on_commit=False) as db:
        async with db.begin():
            company,user,contract,leave,reviewer,_,evidence=await external_setup(db)
            company_id=company.id
            assert await db.scalar(text('SELECT current_user'))=='erp_user'
            await review_insurance_evidence(db,company_id=company.id,evidence_id=evidence.id,reviewed_by=reviewer.id,approved=True)
            row=await calculate_sick_from_history(db,company_id=company.id,leave_request_id=leave.id,insurance_evidence_id=evidence.id,calculated_by=user.id)
            assert row.sick_pay_amount==560
            with pytest.raises(DBAPIError,match='Reviewed external-employment evidence is immutable'):
                async with db.begin_nested():
                    await db.execute(text('UPDATE payroll_insurance_evidence SET reviewed_at=now() WHERE id=:id'),{'id':evidence.id})
            await db.rollback()
        assert await db.scalar(text('SELECT count(*) FROM companies WHERE id=:id'),{'id':company_id})==0


async def test_external_continuation_freezes_original_certificates(employee_engine):
    from app.models.leave_request import LeaveRequest
    from datetime import datetime,UTC
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        company,user,contract,leave,reviewer,_,evidence=await external_setup(db)
        await review_insurance_evidence(db,company_id=company.id,evidence_id=evidence.id,reviewed_by=reviewer.id,approved=True)
        first=await calculate_sick_from_history(db,company_id=company.id,leave_request_id=leave.id,insurance_evidence_id=evidence.id,calculated_by=user.id)
        continuation=LeaveRequest(company_id=company.id,employment_contract_id=contract.id,leave_type='sick',
            start_date=date(2026,10,5),end_date=date(2026,10,9),status='approved',requested_by=user.id,
            approved_by=user.id,approved_at=datetime.now(UTC))
        db.add(continuation);await db.flush()
        second=await calculate_sick_from_history(db,company_id=company.id,leave_request_id=continuation.id,insurance_evidence_id=evidence.id,calculated_by=user.id)
        assert second.insurer_amount==400 and second.employer_amount==0
        assert second.insurance_assessment['external_employment']==first.insurance_assessment['external_employment']


@pytest.mark.parametrize('other_average,expected',[(D(1000),'paid'),(None,'missing'),(D(5500),'blocked')])
async def test_external_first_day_uses_real_salary_and_documented_other_job_average(employee_engine,other_average,expected):
    from test_payroll_sick_first_day import setup_first_day
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        company,user,contract,rate,leave,old=await setup_first_day(db)
        contract.employment_kind='external_secondary'
        employee=await db.get(Employee,contract.employee_id);employee.tax_number='1234567890'
        await db.flush()
        payload=external_payload(contract.id)
        if other_average is not None:
            payload['certificates'][0].update(case_average_daily=other_average,
                case_average_document=deepcopy(payload['certificates'][0]['document']))
        values={name:getattr(old,name) for name in InsuranceEvidenceCreate.model_fields}
        values.update(external_employment=payload,request_key='external-first-day')
        evidence=await create_insurance_evidence(db,company_id=company.id,data=InsuranceEvidenceCreate(**values),created_by=user.id)
        await review_insurance_evidence(db,company_id=company.id,evidence_id=evidence.id,reviewed_by=old.reviewed_by,approved=True)
        args=dict(company_id=company.id,leave_request_id=leave.id,insurance_evidence_id=evidence.id,calculated_by=user.id)
        if expected!='paid':
            with pytest.raises(PayrollSickLeaveDerivationError,match='first-day'):
                await calculate_sick_from_history(db,**args)
        else:
            row=await calculate_sick_from_history(db,**args)
            assert row.daily_benefit_amount==1000 and row.sick_pay_amount==7000
            assert row.reference_period_start is None and row.eligible_days==D('30.44')
            assert row.insurance_assessment['external_employment']['monthly_basis'][0]['scope']=='first_day_documented_separate_averages'


@pytest.mark.parametrize('zero_capacity',[False,True])
async def test_multiple_employers_use_all_certificates_and_never_exceed_remaining_base(employee_engine,zero_capacity):
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        company,user,contract,leave,reviewer,values,_=await external_setup(db)
        values['request_key']='multi-employer-case'
        packet=values['external_employment']
        primary=packet['certificates'][0]
        additional=deepcopy(primary)
        additional.update(employer_identifier='SYNTHETIC-SECOND',employment_kind='secondary')
        packet['certificates'].append(additional)
        packet['declared_other_employer_identifiers'].append('SYNTHETIC-SECOND')
        for month in primary['months']:
            month['contribution_bearing_earnings']='174000' if zero_capacity else '150000'
        for month in additional['months']:
            month['contribution_bearing_earnings']='0' if zero_capacity else ('9500' if month['month'].startswith('2025') else '21000')
        evidence=await create_insurance_evidence(db,company_id=company.id,data=InsuranceEvidenceCreate(**values),created_by=user.id)
        await review_insurance_evidence(db,company_id=company.id,evidence_id=evidence.id,reviewed_by=reviewer.id,approved=True)
        row=await calculate_sick_from_history(db,company_id=company.id,leave_request_id=leave.id,insurance_evidence_id=evidence.id,calculated_by=user.id)
        assert row.eligible_days==365
        assert row.eligible_earnings==(0 if zero_capacity else 17520)
        assert row.sick_pay_amount==(0 if zero_capacity else 336)
        for month in row.insurance_assessment['external_employment']['monthly_basis']:
            assert D(month['own_eligible_earnings'])<=max(D(0),D(month['maximum'])-D(month['other_employer_earnings']))
