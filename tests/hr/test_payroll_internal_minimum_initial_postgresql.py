"""Initial simultaneous internal jobs use actual independently reviewed minimum proof."""
import os
from copy import deepcopy
from datetime import datetime,UTC,date
from decimal import Decimal as D
import pytest
from sqlalchemy import select,text,func
from sqlalchemy.ext.asyncio import AsyncSession
from test_employee_foundation import employee_engine
from test_payroll_minimum_insurance_postgresql import minimum_setup
from app.models.employment_contract import EmploymentContract
from app.models.leave_request import LeaveRequest
from app.models.employee_salary_rate import EmployeeSalaryRate
from app.models.payroll_sick_leave import PayrollSickLeaveCalculation as Sick
from app.schemas.payroll_insurance_evidence import InsuranceEvidenceCreate
from app.services.payroll_insurance_evidence_service import create_insurance_evidence,review_insurance_evidence
from app.services.payroll_sick_history_service import calculate_sick_from_history
from app.services.payroll_sick_leave_service import PayrollSickLeaveDerivationError
from app.services.payroll_internal_sick_salary_service import validate_internal_salary_snapshot
pytestmark=[pytest.mark.asyncio,pytest.mark.skipif(os.getenv('RUN_POSTGRES_E2E')!='1',reason='Isolated PostgreSQL required')]

async def proof(db,company,user,reviewer,values):
    row=await create_insurance_evidence(db,company_id=company.id,data=InsuranceEvidenceCreate(**values),created_by=user.id)
    await review_insurance_evidence(db,company_id=company.id,evidence_id=row.id,reviewed_by=reviewer.id,approved=True)
    return row

async def setup(db,review_other=True):
    company,user,primary,reviewer,leave,values=await minimum_setup(db)
    primary_proof=await proof(db,company,user,reviewer,values)
    await calculate_sick_from_history(db,company_id=company.id,leave_request_id=leave.id,insurance_evidence_id=primary_proof.id,calculated_by=user.id)
    jobs=[]
    for key,fraction in [('a','0.5'),('b','0.25')]:
        contract=EmploymentContract(company_id=company.id,employee_id=primary.employee_id,contract_number='SYNTHETIC minimum '+key,
            contract_type='standard',work_arrangement='part_time',employment_kind='internal_secondary',start_date=leave.start_date,status='active',created_by=user.id)
        db.add(contract);await db.flush()
        order=LeaveRequest(company_id=company.id,employment_contract_id=contract.id,leave_type='sick',start_date=leave.start_date,end_date=leave.end_date,
            status='approved',requested_by=user.id,approved_by=user.id,approved_at=datetime.now(UTC))
        db.add(order);await db.flush()
        own=deepcopy(values);own['request_key']='minimum-'+key;own['minimum_salary'].update(employment_contract_id=contract.id,work_fraction=fraction)
        if review_other or key=='a':evidence=await proof(db,company,user,reviewer,own)
        else:evidence=await create_insurance_evidence(db,company_id=company.id,data=InsuranceEvidenceCreate(**own),created_by=user.id)
        args=dict(company_id=company.id,leave_request_id=order.id,insurance_evidence_id=evidence.id,calculated_by=user.id)
        jobs.append((contract,order,evidence,own,args))
    return company,user,reviewer,jobs

@pytest.mark.parametrize('reverse',[False,True])
async def test_initial_minimum_jobs_are_order_independent_and_freeze_continuation(employee_engine,reverse):
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        company,user,reviewer,jobs=await setup(db)
        if reverse:jobs.reverse()
        first=await calculate_sick_from_history(db,**jobs[0][4]);second=await calculate_sick_from_history(db,**jobs[1][4])
        for row,job in zip((first,second),jobs):
            fraction=D(job[3]['minimum_salary']['work_fraction'])
            assert row.sick_pay_amount==(D('994.21') if fraction==D('.5') else D('497.14'))
            expected=D('8647')*D('1.75')/D('30.44')
            assert abs(D(row.insurance_assessment['internal_salary_basis']['combined_average'])-expected)<D('1e-20')
        snapshot=deepcopy(first.insurance_assessment['internal_salary_basis'])
        pending=next(x for x in snapshot['other_jobs'] if x['contract_id']==jobs[1][0].id)
        assert pending['source_kind']=='first_day_minimum_wage' and pending['insurance_evidence_id']==jobs[1][2].id
        assert (await calculate_sick_from_history(db,**jobs[0][4])).id==first.id
        continued=LeaveRequest(company_id=company.id,employment_contract_id=jobs[0][0].id,leave_type='sick',start_date=date(2026,10,5),end_date=date(2026,10,6),
            status='approved',requested_by=user.id,approved_by=user.id,approved_at=datetime.now(UTC))
        db.add(continued);await db.flush()
        later=await calculate_sick_from_history(db,**dict(jobs[0][4],leave_request_id=continued.id))
        assert later.insurance_assessment['internal_salary_basis']==snapshot and later.employer_amount==0
        invalid=deepcopy(snapshot)
        next(x for x in invalid['other_jobs'] if x['contract_id']==jobs[1][0].id)['basis']['eligible_earnings']='1'
        with pytest.raises(PayrollSickLeaveDerivationError):
            validate_internal_salary_snapshot(invalid,basis=dict(eligible_earnings=first.eligible_earnings,eligible_days=first.eligible_days,limit_reference_end=date(2026,8,31)),contract_id=first.employment_contract_id,case_start=date(2026,9,28))
        await db.execute(text('SET CONSTRAINTS ALL IMMEDIATE'))
        company_id=company.id;await db.rollback()
        assert await db.scalar(text('SELECT count(*) FROM companies WHERE id=:id'),{'id':company_id})==0

@pytest.mark.parametrize('defect',['unreviewed','ambiguous','conflicting_rate','substituted_proof'])
async def test_initial_minimum_peer_cannot_guess_or_substitute_evidence(employee_engine,defect):
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        company,user,reviewer,jobs=await setup(db,review_other=defect!='unreviewed')
        args=jobs[0][4]
        if defect in {'ambiguous','substituted_proof'}:
            if defect=='substituted_proof':await calculate_sick_from_history(db,**args)
            values=deepcopy(jobs[1][3]);values['request_key']='another-proof'
            another=await proof(db,company,user,reviewer,values)
            if defect=='substituted_proof':args=dict(jobs[1][4],insurance_evidence_id=another.id)
        if defect=='conflicting_rate':
            db.add(EmployeeSalaryRate(company_id=company.id,employment_contract_id=jobs[1][0].id,rate_type='monthly',amount=10000,currency_code='UAH',effective_from=date(2026,9,28),created_by=user.id));await db.flush()
        before=await db.scalar(select(func.count()).select_from(Sick))
        with pytest.raises(PayrollSickLeaveDerivationError):await calculate_sick_from_history(db,**args)
        assert await db.scalar(select(func.count()).select_from(Sick))==before

async def test_concurrent_initial_minimum_jobs_retry_once(employee_engine):
    import asyncio
    from sqlalchemy.ext.asyncio import async_sessionmaker
    sessions=async_sessionmaker(employee_engine,expire_on_commit=False)
    async with sessions() as db:
        _,_,_,jobs=await setup(db);args=[job[4] for job in jobs];await db.commit()
    async def calculate(values):
        async with sessions() as db:
            row=await calculate_sick_from_history(db,**values);result=(row.id,row.sick_pay_amount);await db.commit();return result
    first,second,retry=await asyncio.wait_for(asyncio.gather(calculate(args[0]),calculate(args[1]),calculate(args[0])),timeout=30)
    assert first==retry and first[0]!=second[0]
    assert first[1]==D('994.21') and second[1]==D('497.14')

from payroll_migrated_evidence_fixtures import migrated_evidence_engine
@pytest.mark.parametrize('migrated_evidence_engine',['short_insurance'],indirect=True)
async def test_initial_minimum_peers_with_real_runtime_role(migrated_evidence_engine):
    async with AsyncSession(migrated_evidence_engine) as db:assert await db.scalar(text('SELECT current_user'))=='erp_user'
    await test_initial_minimum_jobs_are_order_independent_and_freeze_continuation(migrated_evidence_engine,True)
