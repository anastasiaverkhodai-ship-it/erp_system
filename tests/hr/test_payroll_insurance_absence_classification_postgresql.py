"""Reviewed synthetic absence classifications on actual PostgreSQL."""
import os
from datetime import date,datetime,UTC,timedelta
from decimal import Decimal as D
import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import text
from test_employee_foundation import employee_engine
from test_payroll_short_insurance_earnings_postgresql import short_setup,document
from test_payroll_excluded_insurance_reference_postgresql import excluded_setup
from app.models.leave_request import LeaveRequest
from app.schemas.payroll_insurance_evidence import InsuranceEvidenceCreate
from app.services.payroll_insurance_evidence_service import create_insurance_evidence,review_insurance_evidence,PayrollInsuranceEvidenceError
from app.services.payroll_sick_history_service import calculate_sick_from_history
pytestmark=[pytest.mark.asyncio,pytest.mark.skipif(os.getenv('RUN_POSTGRES_E2E')!='1',reason='Isolated PostgreSQL required')]
REASONS=[('social','maternity_leave'),('social','childcare_leave_under3_or_medical_under6'),
    ('other','employment_suspension_martial_law'),('other','military_service_without_average_pay')]

async def setup(db,period,kind,reason):
    if period=='short':
        company,user,contract,leave,reviewer,values,_=await short_setup(db)
        start=contract.start_date;end=leave.start_date-timedelta(days=1)
        for item in values['short_earnings']['periods']:item['contribution_bearing_earnings']='0'
        packet=values['short_earnings']
    else:
        company,user,contract,leave,reviewer_row,values,_=await excluded_setup(db)
        reviewer=reviewer_row.id
        packet=values['excluded_reference'];start=date.fromisoformat(packet['start']);end=date.fromisoformat(packet['end'])
    absence=LeaveRequest(company_id=company.id,employment_contract_id=contract.id,leave_type=kind,
        start_date=start,end_date=end,status='approved',requested_by=user.id,approved_by=user.id,approved_at=datetime.now(UTC))
    db.add(absence);await db.flush()
    packet['exclusions']=[dict(start=start.isoformat(),end=end.isoformat(),reason=reason,document=document(leave.start_date),leave_request_id=absence.id)]
    values['request_key']='classified-absence'
    return company,user,contract,leave,reviewer,values,absence

@pytest.mark.parametrize('period',['short','completed'])
@pytest.mark.parametrize('kind,reason',REASONS)
async def test_reviewed_linked_absence_replaces_empty_reference(employee_engine,period,kind,reason):
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        company,user,contract,leave,reviewer,values,absence=await setup(db,period,kind,reason)
        evidence=await create_insurance_evidence(db,company_id=company.id,data=InsuranceEvidenceCreate(**values),created_by=user.id)
        await review_insurance_evidence(db,company_id=company.id,evidence_id=evidence.id,reviewed_by=reviewer,approved=True)
        args=dict(company_id=company.id,leave_request_id=leave.id,insurance_evidence_id=evidence.id,calculated_by=user.id)
        row=await calculate_sick_from_history(db,**args)
        assert row.daily_benefit_amount==1000 and row.sick_pay_amount==7000
        key='short_earnings' if period=='short' else 'excluded_reference'
        assert row.insurance_assessment[key]['exclusions'][0]['leave_request_id']==absence.id
        assert (await calculate_sick_from_history(db,**args)).id==row.id
        company_id=company.id;await db.rollback()
        assert await db.scalar(text('SELECT count(*) FROM companies WHERE id=:id'),{'id':company_id})==0

@pytest.mark.parametrize('problem',['missing_link','wrong_link','wrong_reason','cancelled','outside_order','annual'])
async def test_unclassified_or_conflicting_absence_rejected(employee_engine,problem):
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        company,user,contract,leave,reviewer,values,absence=await setup(db,'short','social','maternity_leave')
        item=values['short_earnings']['exclusions'][0]
        if problem=='missing_link':item.pop('leave_request_id')
        if problem=='wrong_link':item['leave_request_id']+=100000
        if problem=='wrong_reason':item['reason']='military_service_without_average_pay'
        if problem=='cancelled':
            absence.status='cancelled';absence.cancelled_by=user.id;absence.cancelled_at=datetime.now(UTC)
        if problem=='outside_order':absence.start_date+=timedelta(days=1)
        if problem=='annual':absence.leave_type='annual';item.pop('leave_request_id')
        await db.flush()
        with pytest.raises(PayrollInsuranceEvidenceError):
            await create_insurance_evidence(db,company_id=company.id,data=InsuranceEvidenceCreate(**values),created_by=user.id)

async def test_legacy_exclusions_serialize_without_new_null_field(employee_engine):
    from app.schemas.payroll_short_insurance_earnings import ShortInsuranceExclusion
    data=dict(start='2026-09-10',end='2026-09-11',reason='unpaid_leave',document=document(date(2026,9,28)))
    assert ShortInsuranceExclusion.model_validate(data).model_dump(mode='json')==data

@pytest.mark.parametrize('kind,reason',REASONS)
async def test_partial_classified_absence_keeps_actual_earnings_and_days(employee_engine,kind,reason):
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        company,user,contract,leave,reviewer,values,absence=await setup(db,'short',kind,reason)
        absence.end_date=absence.start_date+timedelta(days=3)
        packet=values['short_earnings'];packet['exclusions'][0]['end']=absence.end_date.isoformat()
        packet['periods'][0]['contribution_bearing_earnings']='1400'
        await db.flush()
        evidence=await create_insurance_evidence(db,company_id=company.id,data=InsuranceEvidenceCreate(**values),created_by=user.id)
        await review_insurance_evidence(db,company_id=company.id,evidence_id=evidence.id,reviewed_by=reviewer,approved=True)
        row=await calculate_sick_from_history(db,company_id=company.id,leave_request_id=leave.id,insurance_evidence_id=evidence.id,calculated_by=user.id)
        assert row.eligible_days==14 and row.eligible_earnings==1400
        assert row.daily_benefit_amount==100 and row.sick_pay_amount==700
        assert row.insurance_assessment['basis_method']=='reviewed_actual_short_period'

async def test_changed_order_is_rechecked_before_insurance_review(employee_engine):
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        company,user,contract,leave,reviewer,values,absence=await setup(db,'short','social','maternity_leave')
        evidence=await create_insurance_evidence(db,company_id=company.id,data=InsuranceEvidenceCreate(**values),created_by=user.id)
        absence.leave_type='annual';await db.flush()
        with pytest.raises(PayrollInsuranceEvidenceError,match='matching approved'):
            await review_insurance_evidence(db,company_id=company.id,evidence_id=evidence.id,reviewed_by=reviewer,approved=True)
        assert evidence.status=='pending'

async def test_conflicting_social_reasons_cannot_cover_the_same_day(employee_engine):
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        company,user,contract,leave,reviewer,values,absence=await setup(db,'short','social','maternity_leave')
        entries=values['short_earnings']['exclusions']
        entries.append(dict(entries[0],reason='childcare_leave_under3_or_medical_under6'))
        with pytest.raises(PayrollInsuranceEvidenceError,match='Conflicting'):
            await create_insurance_evidence(db,company_id=company.id,data=InsuranceEvidenceCreate(**values),created_by=user.id)

from payroll_migrated_evidence_fixtures import migrated_evidence_engine
@pytest.mark.parametrize('migrated_evidence_engine',['short_insurance'],indirect=True)
async def test_classified_absence_under_runtime_role(migrated_evidence_engine):
    async with AsyncSession(migrated_evidence_engine,expire_on_commit=False) as db:
        company,user,contract,leave,reviewer,values,absence=await setup(db,'short','other','military_service_without_average_pay')
        assert await db.scalar(text('SELECT current_user'))=='erp_user'
        evidence=await create_insurance_evidence(db,company_id=company.id,data=InsuranceEvidenceCreate(**values),created_by=user.id)
        await review_insurance_evidence(db,company_id=company.id,evidence_id=evidence.id,reviewed_by=reviewer,approved=True)
        row=await calculate_sick_from_history(db,company_id=company.id,leave_request_id=leave.id,insurance_evidence_id=evidence.id,calculated_by=user.id)
        assert row.sick_pay_amount==7000
        company_id=company.id;await db.rollback()
        assert await db.scalar(text('SELECT count(*) FROM companies WHERE id=:id'),{'id':company_id})==0
