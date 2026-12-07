"""Coordinated first-day salary corrections use new documented peer bases."""
import os
from copy import deepcopy
from datetime import date
from decimal import Decimal as D
import pytest
from sqlalchemy import select, text, func
from sqlalchemy.ext.asyncio import AsyncSession
from test_employee_foundation import employee_engine
from test_payroll_internal_sick_salary_postgresql import internal_setup, additional_first_day_job
from test_payroll_sick_correction_preview_postgresql import changed_evidence, install_revision_guards
from test_payroll_sick_contract_evidence_correction_postgresql import financialize
from test_payroll_correction_basis_postgresql import protect
from app.models.payroll_sick_leave import PayrollSickLeaveCalculation as Sick
from app.services.payroll_sick_history_service import calculate_sick_from_history
from app.services.payroll_sick_correction_service import request_sick_correction
from app.services.payroll_sick_correction_application_service import apply_unlinked_sick_correction, apply_sick_correction
pytestmark=[pytest.mark.asyncio,pytest.mark.skipif(os.getenv('RUN_POSTGRES_E2E')!='1',reason='Isolated PostgreSQL required')]

async def prepare(db,reverse=False):
    company,user,primary,a,rate,leave,peer,args=await internal_setup(db)
    b,other_rate,certificate=await additional_first_day_job(db,company,user,primary,leave)
    requests=[args,dict(args,leave_request_id=certificate.id)]
    if reverse:requests.reverse()
    rows=[await calculate_sick_from_history(db,**request) for request in requests]
    own=next(row for row in rows if row.employment_contract_id==a.id)
    other=next(row for row in rows if row.employment_contract_id==b.id)
    proof=await changed_evidence(db,company,args)
    request=await request_sick_correction(db,company_id=company.id,original_calculation_id=own.id,
        insurance_evidence_id=proof.id,request_key='coordinated-first-day',
        reason='SYNTHETIC approved correction of two first-day salary rates',requested_by=user.id)
    rate.amount=D('18264');other_rate.amount=D('12176');await db.flush()
    return company,user,peer,own,other,proof,request,other_rate

@pytest.mark.parametrize('reverse',[False,True])
@pytest.mark.parametrize('financial',[False,True])
async def test_coordinated_salary_correction_preserves_old_peer_history(employee_engine,reverse,financial):
    if financial:
        await install_revision_guards(employee_engine);await protect(employee_engine)
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        company,user,peer,own,other,proof,request,_=await prepare(db,reverse)
        snapshots=[deepcopy(row.insurance_assessment) for row in (peer,own,other)]
        if financial:
            await financialize(db,company,user,(peer,own,other))
            args=dict(company_id=company.id,original_sick_id=own.id,insurance_evidence_id=proof.id,
                correction_date=date(2026,10,31),request_key='coordinated-finance',
                reason=request.reason,actor_id=proof.reviewed_by)
            apply=apply_sick_correction
        else:
            args=dict(company_id=company.id,correction_id=request.id,correction_date=date(2026,10,31),reviewed_by=proof.reviewed_by)
            apply=apply_unlinked_sick_correction
        app=await apply(db,**args)
        assert (await apply(db,**args)).id==app.id
        replacements={old:await db.get(Sick,new) for old,new in app.source_replacements.items()}
        assert replacements[str(peer.id)].sick_pay_amount==280
        assert replacements[str(own.id)].sick_pay_amount==2100
        assert replacements[str(other.id)].sick_pay_amount==1400
        for original in (own,other):
            snap=replacements[str(original.id)].insurance_assessment['internal_salary_basis']
            assert D(snap['combined_average'])==1080
            assert len(snap['other_jobs'])==2
        assert [row.insurance_assessment for row in (peer,own,other)]==snapshots
        assert (peer.sick_pay_amount,own.sick_pay_amount,other.sick_pay_amount)==(560,3500,2100)
        await db.execute(text('SET CONSTRAINTS ALL IMMEDIATE'))
        company_id=company.id;await db.rollback()
        assert await db.scalar(text('SELECT count(*) FROM companies WHERE id=:id'),{'id':company_id})==0

async def test_coordinated_salary_correction_cannot_invent_missing_peer_rate(employee_engine):
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        company,user,peer,own,other,proof,request,rate=await prepare(db)
        rate.currency_code='EUR';await db.flush()
        before=await db.scalar(select(func.count()).select_from(Sick))
        from app.services.payroll_sick_leave_service import PayrollSickLeaveDerivationError
        with pytest.raises(PayrollSickLeaveDerivationError):
            await apply_unlinked_sick_correction(db,company_id=company.id,correction_id=request.id,
                correction_date=date(2026,10,31),reviewed_by=proof.reviewed_by)
        assert await db.scalar(select(func.count()).select_from(Sick))==before
        assert request.status=='pending_review'


from payroll_migrated_evidence_fixtures import migrated_evidence_engine

@pytest.mark.parametrize('migrated_evidence_engine',['coordinated_insurance'],indirect=True)
async def test_coordinated_salary_correction_with_real_runtime_role(migrated_evidence_engine):
    async with AsyncSession(migrated_evidence_engine) as db:
        assert await db.scalar(text('SELECT current_user'))=='erp_user'
    await test_coordinated_salary_correction_preserves_old_peer_history(migrated_evidence_engine,True,False)
