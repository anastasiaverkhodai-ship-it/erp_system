"""Real PostgreSQL care calculations, continuity, review and period attribution."""
import os
from datetime import date, datetime, UTC
from decimal import Decimal as D
import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from test_employee_foundation import employee_engine
from test_payroll_insurance_evidence import insurance_setup
from test_payroll_sick_child_care import care_payload
from app.models.leave_request import LeaveRequest
from app.schemas.payroll_insurance_evidence import InsuranceEvidenceCreate
from app.services.payroll_insurance_evidence_service import create_insurance_evidence, review_insurance_evidence, PayrollInsuranceEvidenceError
from app.services.payroll_sick_history_service import calculate_sick_from_history
from app.services.payroll_sick_leave_service import PayrollSickLeaveDerivationError
from app.services.payroll_sick_allocation import sick_period_amount
pytestmark=[pytest.mark.asyncio, pytest.mark.skipif(os.getenv('RUN_POSTGRES_E2E')!='1',reason='Isolated PostgreSQL required')]


async def care_setup(db, category='child_outpatient', *, payload=None, total=120):
    company,user,contract,leave,reviewer,data,_=await insurance_setup(db,total=total)
    values=data.model_dump(); values.update(child_care=payload or care_payload(category),request_key='child-care-case')
    data=InsuranceEvidenceCreate(**values)
    evidence=await create_insurance_evidence(db,company_id=company.id,data=data,created_by=user.id)
    return company,user,contract,leave,reviewer,data,evidence


@pytest.mark.parametrize('category', ['child_outpatient','child_inpatient','child_family',
                                     'usual_carer_ill','child_rehabilitation'])
async def test_care_financed_by_insurer_from_first_day(employee_engine,category):
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        company,user,contract,leave,reviewer,data,evidence=await care_setup(db,category)
        args=dict(company_id=company.id,leave_request_id=leave.id,insurance_evidence_id=evidence.id,calculated_by=user.id)
        assert (await create_insurance_evidence(db,company_id=company.id,data=data,created_by=user.id)).id==evidence.id
        with pytest.raises(PayrollInsuranceEvidenceError,match='Verified'):
            await calculate_sick_from_history(db,**args)
        with pytest.raises(PayrollInsuranceEvidenceError,match='independent'):
            await review_insurance_evidence(db,company_id=company.id,evidence_id=evidence.id,reviewed_by=user.id,approved=True)
        await review_insurance_evidence(db,company_id=company.id,evidence_id=evidence.id,reviewed_by=reviewer.id,approved=True)
        row=await calculate_sick_from_history(db,**args)
        assert row.employer_days == 0 and row.employer_amount == 0
        assert row.insurer_days == 7 and row.insurer_amount == 560
        assert row.insurance_assessment['child_care']==data.child_care.model_dump(mode='json')
        assert sick_period_amount(row,leave,date(2026,9,1),date(2026,9,30)) == (3,D(240))
        assert sick_period_amount(row,leave,date(2026,10,1),date(2026,10,31)) == (4,D(320))
        assert all(item['payer']=='insurer' for item in row.insurance_assessment['daily_allocation'])
        assert (await calculate_sick_from_history(db,**args)).id==row.id


async def test_care_continuation_consumes_same_documented_interval(employee_engine):
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        payload=care_payload();payload['care_end']='2026-10-11'
        company,user,contract,leave,reviewer,_,evidence=await care_setup(db,payload=payload)
        await review_insurance_evidence(db,company_id=company.id,evidence_id=evidence.id,reviewed_by=reviewer.id,approved=True)
        first=await calculate_sick_from_history(db,company_id=company.id,leave_request_id=leave.id,insurance_evidence_id=evidence.id,calculated_by=user.id)
        continuation=LeaveRequest(company_id=company.id,employment_contract_id=contract.id,
            leave_type='sick',start_date=date(2026,10,5),end_date=date(2026,10,11),status='approved',
            requested_by=user.id,approved_by=user.id,approved_at=datetime.now(UTC))
        db.add(continuation);await db.flush()
        second=await calculate_sick_from_history(db,company_id=company.id,leave_request_id=continuation.id,insurance_evidence_id=evidence.id,calculated_by=user.id)
        assert second.insurer_amount==560 and second.employer_amount==0
        assert second.insurance_assessment['initial_calculation_id']==first.id
        continuation2=LeaveRequest(company_id=company.id,employment_contract_id=contract.id,
            leave_type='sick',start_date=date(2026,10,12),end_date=date(2026,10,13),status='approved',
            requested_by=user.id,approved_by=user.id,approved_at=datetime.now(UTC))
        db.add(continuation2);await db.flush()
        with pytest.raises(PayrollSickLeaveDerivationError,match='outside the reviewed'):
            await calculate_sick_from_history(db,company_id=company.id,leave_request_id=continuation2.id,insurance_evidence_id=evidence.id,calculated_by=user.id)


@pytest.mark.parametrize('leave_type',['annual','additional','unpaid','other'])
async def test_excluded_or_unclassified_overlapping_leave_blocks_payment(employee_engine,leave_type):
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        company,user,contract,leave,reviewer,_,evidence=await care_setup(db)
        await review_insurance_evidence(db,company_id=company.id,evidence_id=evidence.id,reviewed_by=reviewer.id,approved=True)
        other=LeaveRequest(company_id=company.id,employment_contract_id=contract.id,
            leave_type=leave_type,start_date=leave.start_date,end_date=leave.end_date,status='approved',
            requested_by=user.id,approved_by=user.id,approved_at=datetime.now(UTC))
        db.add(other);await db.flush()
        with pytest.raises(PayrollSickLeaveDerivationError,match='overlapping non-sick'):
            await calculate_sick_from_history(db,company_id=company.id,leave_request_id=leave.id,insurance_evidence_id=evidence.id,calculated_by=user.id)


async def test_documented_chornobyl_child_full_rate_without_general_entitlement(employee_engine):
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        payload=care_payload()
        payload['chornobyl_child_document']=payload['medical_certificate'].copy()
        payload['parent_or_substitute_document']=payload['relationship_document'].copy()
        payload['chornobyl_care_opinion']=payload['medical_certificate'].copy()
        company,user,contract,leave,reviewer,_,evidence=await care_setup(db,payload=payload,total=12)
        await review_insurance_evidence(db,company_id=company.id,evidence_id=evidence.id,reviewed_by=reviewer.id,approved=True)
        row=await calculate_sick_from_history(db,company_id=company.id,leave_request_id=leave.id,insurance_evidence_id=evidence.id,calculated_by=user.id)
        assert evidence.entitlement=='standard'
        assert row.benefit_percent==100 and row.insurer_amount==560 and row.employer_amount==0


async def test_care_correction_retains_original_and_rejects_another_child(employee_engine):
    from sqlalchemy import select, func
    from app.models.payroll_sick_leave import PayrollSickLeaveCalculation
    from app.services.payroll_sick_leave_service import PayrollSickLeaveConflictError
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        company,user,contract,leave,reviewer,data,evidence=await care_setup(db)
        await review_insurance_evidence(db,company_id=company.id,evidence_id=evidence.id,reviewed_by=reviewer.id,approved=True)
        args=dict(company_id=company.id,leave_request_id=leave.id,insurance_evidence_id=evidence.id,calculated_by=user.id)
        original=await calculate_sick_from_history(db,**args)
        values=data.model_dump();values.update(total_service_months=12,request_key='reviewed-correction')
        corrected=await create_insurance_evidence(db,company_id=company.id,data=InsuranceEvidenceCreate(**values),created_by=user.id)
        await review_insurance_evidence(db,company_id=company.id,evidence_id=corrected.id,reviewed_by=reviewer.id,approved=True)
        replacement,sources=await calculate_sick_from_history(db,**dict(args,insurance_evidence_id=corrected.id),_preview_replacement_of=original.id)
        assert replacement.insurer_amount==280 and replacement.employer_amount==0
        assert original.insurer_amount==560 and sources
        assert await db.scalar(select(func.count()).select_from(PayrollSickLeaveCalculation))==1
        values['child_care']['child_identity_reference']='ANOTHER synthetic child'
        values['request_key']='wrong-child'
        wrong=await create_insurance_evidence(db,company_id=company.id,data=InsuranceEvidenceCreate(**values),created_by=user.id)
        await review_insurance_evidence(db,company_id=company.id,evidence_id=wrong.id,reviewed_by=reviewer.id,approved=True)
        with pytest.raises(PayrollSickLeaveConflictError,match='documented child'):
            await calculate_sick_from_history(db,**dict(args,insurance_evidence_id=wrong.id),_preview_replacement_of=original.id)


from payroll_migrated_evidence_fixtures import migrated_evidence_engine

@pytest.mark.parametrize('migrated_evidence_engine',['payroll'],indirect=True)
async def test_care_on_current_migrated_schema_and_runtime_role(migrated_evidence_engine):
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError
    async with AsyncSession(migrated_evidence_engine,expire_on_commit=False) as db:
        async with db.begin():
            company,user,contract,leave,reviewer,data,evidence=await care_setup(db)
            company_id=company.id
            assert await db.scalar(text('SELECT current_user'))=='erp_user'
            from alembic.config import Config
            from alembic.script import ScriptDirectory
            assert await db.scalar(text('SELECT version_num FROM alembic_version'))==ScriptDirectory.from_config(Config('alembic.ini')).get_current_head()
            await review_insurance_evidence(db,company_id=company.id,evidence_id=evidence.id,reviewed_by=reviewer.id,approved=True)
            row=await calculate_sick_from_history(db,company_id=company.id,leave_request_id=leave.id,insurance_evidence_id=evidence.id,calculated_by=user.id)
            assert row.insurer_amount==560 and row.employer_amount==0
            with pytest.raises(DBAPIError,match='Reviewed child-care evidence is immutable'):
                async with db.begin_nested():
                    await db.execute(text("UPDATE payroll_insurance_evidence SET reviewed_at=now() WHERE id=:id"),{'id':evidence.id})
            await db.rollback()
        assert await db.scalar(text('SELECT count(*) FROM companies WHERE id=:id'),{'id':company_id})==0


@pytest.mark.parametrize('category',['child_outpatient','child_sanatorium'])
async def test_documented_chornobyl_care_longer_than_fourteen_days(employee_engine,category):
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        payload=care_payload();payload.update(category=category,care_end='2026-10-20')
        for field in ('chornobyl_child_document','parent_or_substitute_document','chornobyl_care_opinion'):
            payload[field]=payload['medical_certificate'].copy()
        company,user,contract,leave,reviewer,_,evidence=await care_setup(db,payload=payload,total=12)
        leave.end_date=date(2026,10,20);await db.flush()
        await review_insurance_evidence(db,company_id=company.id,evidence_id=evidence.id,reviewed_by=reviewer.id,approved=True)
        row=await calculate_sick_from_history(db,company_id=company.id,leave_request_id=leave.id,insurance_evidence_id=evidence.id,calculated_by=user.id)
        assert row.insurer_days==23 and row.insurer_amount==1840 and row.employer_amount==0


async def test_concurrent_care_review_and_calculation_have_one_result(employee_engine):
    import asyncio
    from sqlalchemy import select, func
    from app.models.payroll_sick_leave import PayrollSickLeaveCalculation
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        company,user,contract,leave,reviewer,_,evidence=await care_setup(db)
        company_id,author_id,reviewer_id,evidence_id,leave_id=company.id,user.id,reviewer.id,evidence.id,leave.id
        await db.commit()
    async def review():
        async with AsyncSession(employee_engine,expire_on_commit=False) as db:
            try:
                async with db.begin():
                    await review_insurance_evidence(db,company_id=company_id,evidence_id=evidence_id,reviewed_by=reviewer_id,approved=True)
                return 'reviewed'
            except PayrollInsuranceEvidenceError as exc:
                assert 'already been reviewed' in str(exc)
                return 'already reviewed'
    assert sorted(await asyncio.wait_for(asyncio.gather(review(),review()),timeout=15))==['already reviewed','reviewed']
    async def calculate():
        async with AsyncSession(employee_engine,expire_on_commit=False) as db:
            async with db.begin():
                row=await calculate_sick_from_history(db,company_id=company_id,leave_request_id=leave_id,insurance_evidence_id=evidence_id,calculated_by=author_id)
                return row.id
    ids=await asyncio.wait_for(asyncio.gather(calculate(),calculate()),timeout=15)
    assert ids[0]==ids[1]
    async with AsyncSession(employee_engine) as db:
        assert await db.scalar(select(func.count()).select_from(PayrollSickLeaveCalculation).where(PayrollSickLeaveCalculation.company_id==company_id))==1
