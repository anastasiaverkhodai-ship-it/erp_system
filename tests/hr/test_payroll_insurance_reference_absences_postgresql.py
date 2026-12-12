"""Actual completed ERP payroll months with reviewed absence evidence."""
import os
from datetime import date,datetime,UTC
from decimal import Decimal as D
from uuid import uuid4
import pytest
from sqlalchemy import select,text
from sqlalchemy.ext.asyncio import AsyncSession
from test_employee_foundation import employee_engine
from test_payroll_average_history import seed
from payroll_sick_history_salary_fixture import sick_history_month
from test_payroll_insurance_absence_classification_postgresql import REASONS
from test_payroll_short_insurance_earnings_postgresql import document
from app.models.user import User
from app.models.leave_request import LeaveRequest
from app.models.payroll_statutory import PayrollStatutoryComponent as Component
from app.schemas.payroll_insurance_evidence import InsuranceEvidenceCreate
from app.services.payroll_statutory_service import create_statutory_rate,calculate_payroll_statutory_result
from app.services.payroll_insurance_evidence_service import create_insurance_evidence,review_insurance_evidence,PayrollInsuranceEvidenceError
from app.services.payroll_sick_history_service import calculate_sick_from_history
from app.services.payroll_average_history_service import PayrollAverageHistoryError
from app.services.payroll_sick_leave_service import list_sick_leave_calculation_sources
pytestmark=[pytest.mark.asyncio,pytest.mark.skipif(os.getenv('RUN_POSTGRES_E2E')!='1',reason='Isolated PostgreSQL required')]

async def reference_setup(db,kind='social',reason='maternity_leave'):
    company,user,contract,leave,histories=await seed(db,erp_month=True)
    contract.employment_kind='primary';leave.leave_type='sick'
    reviewer=User(email=f'reference-review-{uuid4().hex}@example.test',password_hash='synthetic-only',first_name='Test',last_name='Reviewer',is_active=True)
    absence=LeaveRequest(company_id=company.id,employment_contract_id=contract.id,leave_type=kind,
        start_date=date(2026,8,1),end_date=date(2026,8,4),status='approved',requested_by=user.id,approved_by=user.id,approved_at=datetime.now(UTC))
    db.add_all([reviewer,absence]);await db.flush()
    _,calc=await sick_history_month(db,company,user,contract,salary_only=True)
    assert calc.gross_amount==D('3100.00')
    for component,rate in [(Component.PERSONAL_INCOME_TAX,D('.18')),(Component.MILITARY_LEVY,D('.05')),(Component.UNIFIED_SOCIAL_CONTRIBUTION,D('.22'))]:
        await create_statutory_rate(db,company_id=company.id,component=component,rate=rate,effective_from=date(2026,1,1),effective_to=None,actor_user_id=user.id)
    await calculate_payroll_statutory_result(db,company_id=company.id,payroll_calculation_id=calc.id,actor_user_id=user.id)
    values=dict(employee_id=contract.employee_id,case_start=leave.start_date,total_service_months=120,recent_service_months=12,
        document_reference='SYNTHETIC service extract',issued_on=leave.start_date,request_key='reference-absence',
        reference_absences=dict(employment_contract_id=contract.id,start='2025-09-01',end='2026-08-31',exclusions=[dict(
            start=absence.start_date.isoformat(),end=absence.end_date.isoformat(),reason=reason,document=document(leave.start_date),leave_request_id=absence.id)]))
    return company,user,contract,leave,reviewer,absence,calc,values

@pytest.mark.parametrize('kind,reason',REASONS)
async def test_completed_erp_month_uses_actual_salary_and_excludes_documented_days(employee_engine,kind,reason):
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        company,user,contract,leave,reviewer,absence,calc,values=await reference_setup(db,kind,reason)
        evidence=await create_insurance_evidence(db,company_id=company.id,data=InsuranceEvidenceCreate(**values),created_by=user.id)
        await review_insurance_evidence(db,company_id=company.id,evidence_id=evidence.id,reviewed_by=reviewer.id,approved=True)
        args=dict(company_id=company.id,leave_request_id=leave.id,insurance_evidence_id=evidence.id,calculated_by=user.id)
        row=await calculate_sick_from_history(db,**args)
        sources=await list_sick_leave_calculation_sources(db,company_id=company.id,sick_leave_calculation_id=row.id)
        erp=next(x for x in sources if x.source_type=='payroll_calculation')
        assert erp.source_id==calc.id and erp.earnings_amount==3100 and erp.eligible_days==27
        assert row.eligible_earnings==29820 and row.eligible_days==361
        assert row.insurance_assessment['reference_absences']==evidence.reference_absences
        assert (await calculate_sick_from_history(db,**args)).id==row.id
        continuation=LeaveRequest(company_id=company.id,employment_contract_id=contract.id,leave_type='sick',
            start_date=date(2026,10,5),end_date=date(2026,10,6),status='approved',requested_by=user.id,
            approved_by=user.id,approved_at=datetime.now(UTC))
        db.add(continuation);await db.flush()
        continued=await calculate_sick_from_history(db,**dict(args,leave_request_id=continuation.id))
        assert continued.daily_benefit_amount==row.daily_benefit_amount
        assert continued.insurer_amount==row.daily_benefit_amount*2 and continued.employer_amount==0
        assert continued.insurance_assessment['reference_absences']==row.insurance_assessment['reference_absences']
        company_id=company.id;await db.rollback()
        assert await db.scalar(text('SELECT count(*) FROM companies WHERE id=:id'),{'id':company_id})==0

@pytest.mark.parametrize('problem',['missing_link','wrong_window','wrong_contract','changed_order'])
async def test_completed_reference_rejects_unscoped_or_changed_documents(employee_engine,problem):
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        company,user,contract,leave,reviewer,absence,calc,values=await reference_setup(db)
        packet=values['reference_absences']
        if problem=='missing_link':packet['exclusions'][0].pop('leave_request_id')
        if problem=='wrong_window':packet['start']='2025-10-01'
        if problem=='wrong_contract':packet['employment_contract_id']+=100000
        if problem=='changed_order':
            evidence=await create_insurance_evidence(db,company_id=company.id,data=InsuranceEvidenceCreate(**values),created_by=user.id)
            absence.leave_type='annual';await db.flush()
            with pytest.raises(PayrollInsuranceEvidenceError):
                await review_insurance_evidence(db,company_id=company.id,evidence_id=evidence.id,reviewed_by=reviewer.id,approved=True)
        else:
            with pytest.raises(ValueError):
                await create_insurance_evidence(db,company_id=company.id,data=InsuranceEvidenceCreate(**values),created_by=user.id)

async def test_erp_classification_cannot_override_imported_history(employee_engine):
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        company,user,contract,leave,reviewer,absence,calc,values=await reference_setup(db)
        absence.start_date=date(2026,7,1);absence.end_date=date(2026,7,4)
        entry=values['reference_absences']['exclusions'][0];entry.update(start='2026-07-01',end='2026-07-04');await db.flush()
        evidence=await create_insurance_evidence(db,company_id=company.id,data=InsuranceEvidenceCreate(**values),created_by=user.id)
        await review_insurance_evidence(db,company_id=company.id,evidence_id=evidence.id,reviewed_by=reviewer.id,approved=True)
        with pytest.raises(PayrollAverageHistoryError,match='cannot override imported'):
            await calculate_sick_from_history(db,company_id=company.id,leave_request_id=leave.id,insurance_evidence_id=evidence.id,calculated_by=user.id)

from payroll_migrated_evidence_fixtures import migrated_evidence_engine
@pytest.mark.parametrize('migrated_evidence_engine',['reference_insurance'],indirect=True)
async def test_reference_absences_runtime_and_frozen_review(migrated_evidence_engine):
    from sqlalchemy.exc import DBAPIError
    async with AsyncSession(migrated_evidence_engine,expire_on_commit=False) as db:
        company,user,contract,leave,reviewer,absence,calc,values=await reference_setup(db,'other','military_service_without_average_pay')
        assert await db.scalar(text('SELECT current_user'))=='erp_user'
        evidence=await create_insurance_evidence(db,company_id=company.id,data=InsuranceEvidenceCreate(**values),created_by=user.id)
        await review_insurance_evidence(db,company_id=company.id,evidence_id=evidence.id,reviewed_by=reviewer.id,approved=True)
        row=await calculate_sick_from_history(db,company_id=company.id,leave_request_id=leave.id,insurance_evidence_id=evidence.id,calculated_by=user.id)
        assert row.eligible_days==361
        with pytest.raises(DBAPIError,match='Reviewed reference absences are immutable'):
            async with db.begin_nested():
                await db.execute(text('UPDATE payroll_insurance_evidence SET reviewed_at=now() WHERE id=:id'),{'id':evidence.id})
        company_id=company.id;await db.rollback()
        assert await db.scalar(text('SELECT count(*) FROM companies WHERE id=:id'),{'id':company_id})==0

async def test_unclassified_social_absence_still_requires_pay_source(employee_engine):
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        company,user,contract,leave,reviewer,absence,calc,values=await reference_setup(db)
        values.pop('reference_absences')
        evidence=await create_insurance_evidence(db,company_id=company.id,data=InsuranceEvidenceCreate(**values),created_by=user.id)
        await review_insurance_evidence(db,company_id=company.id,evidence_id=evidence.id,reviewed_by=reviewer.id,approved=True)
        with pytest.raises(PayrollAverageHistoryError,match='no calculated pay source'):
            await calculate_sick_from_history(db,company_id=company.id,leave_request_id=leave.id,insurance_evidence_id=evidence.id,calculated_by=user.id)
