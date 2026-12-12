"""Synthetic reviewed new employment after sealed payroll. Isolated PostgreSQL.

Relevant deployed source/application guards run unchanged; actual whole-chain
upgrade/downgrade and runtime ACL use the separate composite cutover gate.
"""
import os
from copy import deepcopy
from datetime import UTC,date,datetime,time,timedelta
from decimal import Decimal as D
from uuid import uuid4
from unittest.mock import patch
import pytest,pytest_asyncio
from alembic import op
from sqlalchemy import select,text,update,func
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from test_employee_foundation import employee_engine
from test_payroll_tax_policy_corrections_postgresql import tax_engine,_install_guard_migration,_rows
from test_payroll_psp_claims_postgresql import psp_engine,setup_case,doc,register_claim,approve
from test_payroll_minimum_wage_month_corrections_postgresql import minimum_month_engine
from test_payroll_income_classification_postgresql import classification_engine
from test_payroll_psp_monthly_postgresql import seed_month
from test_payroll_psp_tax_corrections_postgresql import financial_setup,change
from app.models.employment_contract import EmploymentContract
from app.models.employee_salary_rate import EmployeeSalaryRate
from app.models.payroll import PayrollCalculation,PayrollCalculationLine,PayrollPeriod,PayrollInput,PayrollInputSalarySlice
from app.models.payroll_statutory import PayrollStatutoryComponent as Component,PayrollStatutoryResult as Result,PayrollStatutoryResultLine as TaxLine
from app.models.payroll_psp import PayrollPSPMonthlyDecision as Decision,PayrollCalculationPSPBinding as Binding
from app.models.payroll_sick_correction_application import PayrollSickCorrectionApplication as Application,PayrollSickPayrollRevision as Revision
from app.models.payroll_employment_expansion import PayrollEmploymentExpansionRequest as Request,PayrollEmploymentExpansionReview as Review
from app.models.payroll_disbursement import PayrollDisbursement
from app.models.employment_event import EmploymentEvent
from app.models.time_attendance import AttendanceRecord
from app.schemas.employment_event import EmploymentEventCreate
from app.schemas.time_attendance import WorkScheduleCreate,EmploymentScheduleAssignmentCreate,AttendanceCreate
from app.schemas.payroll_employment_expansion import EmploymentExpansionCreate
from app.services.employment_event_service import create_employment_event
from app.services.time_attendance_service import create_work_schedule,create_schedule_assignment,create_attendance
from app.services.payroll_calculation_service import calculate_payroll_input
from app.services.payroll_statutory_service import create_statutory_rate,PayrollStatutoryValidationError
from app.services.payroll_employment_expansion_service import request_employment_expansion,apply_employment_expansion
from app.services.payroll_employment_expansion_fresh import EmploymentExpansionError
from app.services.payroll_psp_retained_replay import replay_retained_employee_decision
from app.services.payroll_tax_policy_correction_source import source_hash,snapshot_row
from app.services.payroll_tax_policy_correction_service import request_tax_policy_correction,apply_tax_policy_correction
from app.services.payroll_sick_settlement_service import sick_settlement_summary

pytestmark=[pytest.mark.asyncio,pytest.mark.skipif(os.getenv('RUN_POSTGRES_E2E')!='1',reason='Disposable PostgreSQL required')]
START,END=date(2026,9,1),date(2026,9,30)
CORRECTION=date(2026,10,29)
HISTORY=(PayrollInput,PayrollInputSalarySlice,PayrollCalculation,PayrollCalculationLine,Result,TaxLine,Decision,Binding,PayrollDisbursement)


@pytest_asyncio.fixture
async def expansion_engine(classification_engine):
    await _install_guard_migration(classification_engine,'p13pspepi261208_employment_episodes.py')
    execute=op.execute
    def isolated(statement,*args,**kwargs):
        sql=str(statement).strip()
        if sql.startswith(('CREATE TABLE payroll_employment_expansion_requests','CREATE TABLE payroll_employment_expansion_reviews')):return None
        if sql.startswith('DO $$ BEGIN IF EXISTS') and 'GRANT SELECT,INSERT ON payroll_employment_expansion_requests' in sql:return None
        return execute(statement,*args,**kwargs)
    with patch.object(op,'execute',isolated):
        await _install_guard_migration(classification_engine,'p13empmonth261208_reviewed_employment_month_expansion.py')
    yield classification_engine


async def hr(db,case,contract,kind,day):
    return await create_employment_event(db,company_id=case.company.id,contract_id=contract.id,created_by=case.creator.id,
        data=EmploymentEventCreate(event_type=kind,effective_date=day,order_date=day,order_number='SYNTHETIC-'+kind,
            request_key='SYNTHETIC-HR-'+uuid4().hex,reason='SYNTHETIC native documented employment transition',
            **({'termination_basis':dict(ground='other',labour_code_provision='38',source_reference='SYNTHETIC voluntary written resignation')} if kind=='termination' else {})))


async def new_contract(db,case,*,start=date(2026,9,21),salary=2200,actual=True):
    row=EmploymentContract(company_id=case.company.id,employee_id=case.employee.id,contract_number='SYNTHETIC-NEW-'+uuid4().hex,
        contract_type='standard',employment_kind='primary',work_arrangement='part_time',start_date=start,status='active',created_by=case.creator.id)
    db.add(row);await db.flush();await hr(db,case,row,'hire',start)
    db.add(EmployeeSalaryRate(company_id=case.company.id,employment_contract_id=row.id,rate_type='monthly',amount=salary,
        currency_code='UAH',effective_from=start,created_by=case.creator.id));await db.flush()
    if actual:
        schedule=await create_work_schedule(db,company_id=case.company.id,created_by=case.creator.id,data=WorkScheduleCreate(
            code='SYNTHETIC-'+uuid4().hex,name='SYNTHETIC actual two-hour schedule',timezone='UTC',days=[dict(weekday=i,
                is_working_day=i<=5,start_time=time(9) if i<=5 else None,end_time=time(11) if i<=5 else None) for i in range(1,8)]))
        await create_schedule_assignment(db,company_id=case.company.id,contract_id=row.id,created_by=case.creator.id,
            data=EmploymentScheduleAssignmentCreate(work_schedule_id=schedule.id,effective_from=start))
        day=start
        while day<=END:
            if day.isoweekday()<=5:
                await create_attendance(db,company_id=case.company.id,created_by=case.creator.id,data=AttendanceCreate(
                    employment_contract_id=row.id,work_date=day,status='present',
                    actual_start_at=datetime.combine(day,time(9),UTC),actual_end_at=datetime.combine(day,time(11),UTC),
                    note='SYNTHETIC actual recorded work'))
            day+=timedelta(days=1)
    return row


async def old_paid(db,*,historical_scope=False):
    case=await setup_case(db);case.contract.start_date=date(2026,1,1);case.contract.work_arrangement='part_time'
    # Native documented termination is recorded before final payroll freezes it.
    await db.flush();await hr(db,case,case.contract,'hire',case.contract.start_date)
    await hr(db,case,case.contract,'termination',date(2026,9,10))
    period=PayrollPeriod(company_id=case.company.id,year=2026,month=9,start_date=START,end_date=END,status='draft',created_by=case.creator.id)
    db.add(period);await db.flush();case.period=period
    rate=EmployeeSalaryRate(company_id=case.company.id,employment_contract_id=case.contract.id,rate_type='monthly',amount=22000,
        currency_code='UAH',effective_from=date(2026,1,1),effective_to=date(2026,9,10),created_by=case.creator.id)
    inp=PayrollInput(company_id=case.company.id,payroll_period_id=period.id,employment_contract_id=case.contract.id,
        monthly_norm_minutes=10560,scheduled_minutes=960,worked_minutes=960,created_by=case.creator.id)
    db.add_all([rate,inp]);await db.flush()
    db.add(PayrollInputSalarySlice(company_id=case.company.id,payroll_input_id=inp.id,salary_rate_id=rate.id,salary_rate_type='monthly',
        salary_rate_amount=22000,currency_code='UAH',effective_from=START,effective_to=date(2026,9,10),scheduled_minutes=960,worked_minutes=960))
    await db.flush();period.status='finalized';period.finalized_by=case.creator.id;period.finalized_at=datetime.now(UTC);await db.flush()
    calc=await calculate_payroll_input(db,company_id=case.company.id,payroll_input_id=inp.id,calculated_by=case.creator.id,
        minimum_wage_context={'full_time_norm_minutes':10560,'norm_reference':'SYNTHETIC independently verified full time month'})
    case.calculations=[calc]
    for component,rate_value in [(Component.PERSONAL_INCOME_TAX,'.18'),(Component.MILITARY_LEVY,'.05'),(Component.UNIFIED_SOCIAL_CONTRIBUTION,'.22')]:
        await create_statutory_rate(db,company_id=case.company.id,component=component,rate=D(rate_value),effective_from=date(2026,1,1),effective_to=None,actor_user_id=case.creator.id)
    application=await doc(db,case);case.claim=await register_claim(db,case,application);await approve(db,case,case.claim)
    await db.commit();await financial_setup(db,case,paid=True)
    if historical_scope:
        req=await request_tax_policy_correction(db,company_id=case.company.id,data=change(case),actor_id=case.creator.id)
        applied=await apply_tax_policy_correction(db,company_id=case.company.id,request_id=req.id,actor_id=case.reviewer.id)
        await db.commit();case.calculations=[await db.get(PayrollCalculation,applied.payroll_calculation_ids[0])]
    return case


async def expanded_case(db,*,salary=2200,new_application=True,historical_scope=False,actual=True):
    case=await old_paid(db,historical_scope=historical_scope)
    case.peer=await new_contract(db,case,salary=salary,actual=actual)
    if new_application:
        application=await doc(db,case,issued=case.peer.start_date,received=case.peer.start_date)
        case.new_claim=await register_claim(db,case,application,parent=case.claim.id,kind='change')
        await approve(db,case,case.new_claim)
    await db.commit();return case


def command(case,key='SYNTHETIC-EXPANSION'):
    return EmploymentExpansionCreate(calculation_id=case.calculations[0].id,request_key=key,correction_date=CORRECTION,
        reason='SYNTHETIC independently verified newly registered same-month employment',fresh_contract_norms=[dict(
            employment_contract_id=case.peer.id,full_time_norm_minutes=10560,norm_reference='SYNTHETIC verified full-time calendar')])


@pytest.mark.parametrize('historical_scope',[False,True])
async def test_paid_old_decision_expands_atomically_once_and_preserves_every_payment(expansion_engine,historical_scope):
    async with AsyncSession(expansion_engine,expire_on_commit=False) as db:
        case=await expanded_case(db,historical_scope=historical_scope)
        before=await _rows(db,case.company.id,HISTORY)
        req=await request_employment_expansion(db,company_id=case.company.id,data=command(case),actor_id=case.creator.id)
        assert (await request_employment_expansion(db,company_id=case.company.id,data=command(case),actor_id=case.creator.id)).id==req.id
        await db.commit()
        applied=await apply_employment_expansion(db,company_id=case.company.id,request_id=req.id,actor_id=case.reviewer.id)
        await db.commit()
        review=await db.scalar(select(Review).where(Review.company_id==case.company.id,Review.request_id==req.id))
        assert len(review.output_members['replacements'])==len(review.output_members['fresh'])==1
        after=await _rows(db,case.company.id,HISTORY)
        assert all(all(row in after[table] for row in rows) for table,rows in before.items())
        replacement=review.output_members['replacements'][0]['replacement_calculation_id'];fresh=review.output_members['fresh'][0]['payroll_calculation_id']
        assert len(applied.payroll_calculation_ids)==2
        assert (await db.get(PayrollCalculation,fresh)).revision==1
        assert await db.scalar(select(Revision.id).where(Revision.company_id==case.company.id,Revision.replacement_calculation_id==fresh)) is None
        decision=await db.scalar(select(Decision).join(Binding,(Binding.company_id==Decision.company_id)&(Binding.decision_id==Decision.id)).where(Binding.calculation_id==fresh))
        assert decision.source_snapshot['claim_selection']['mode']=='reviewed_employment'
        assert D(decision.decision['entitlement']['applied'])==1664
        assert D(decision.decision['entitlement']['eligible_wage'])==2800
        results=list((await db.scalars(select(Result).where(Result.company_id==case.company.id,Result.payroll_calculation_id.in_([replacement,fresh])))).all())
        assert sum(row.net_amount for row in results)==D('2455.52')
        state=await sick_settlement_summary(db,company_id=case.company.id,calculation_id=replacement,as_of=CORRECTION)
        assert state['employee_settled']==case.results[0].net_amount and state['employee_due']==0
        assert (await apply_employment_expansion(db,company_id=case.company.id,request_id=req.id,actor_id=case.reviewer.id)).id==applied.id


async def test_actual_paid_then_later_native_termination_and_rehire_retains_previous_month(expansion_engine):
    async with AsyncSession(expansion_engine,expire_on_commit=False) as db:
        case=await seed_month(db);await financial_setup(db,case,paid=True)
        frozen=snapshot_row(case.contract)
        await hr(db,case,case.contract,'termination',date(2026,10,10));await db.commit()
        case.peer=await new_contract(db,case,start=date(2026,11,1),actual=False)
        await db.commit()
        originals,period,decision,witness=await replay_retained_employee_decision(db,company_id=case.company.id,calculation_id=case.calculations[0].id)
        proof=witness[0]['retained_employment_state']
        assert proof['frozen_contract']==frozen and proof['frozen_contract']['end_date'] is None
        assert proof['current_contract']['end_date']=='2026-10-10'
        assert len(proof['verified_later_events'])==1
        assert period.id==case.period.id and len(originals)==1


async def test_positive_old_pit_difference_waits_for_actual_underpayment_adapter(expansion_engine):
    async with AsyncSession(expansion_engine,expire_on_commit=False) as db:
        case=await expanded_case(db,salary=11000)
        req=await request_employment_expansion(db,company_id=case.company.id,data=command(case),actor_id=case.creator.id);await db.commit()
        before=await _rows(db,case.company.id,HISTORY+(Application,Revision,Review))
        with pytest.raises(EmploymentExpansionError,match='PIT_UNDERPAYMENT'):
            await apply_employment_expansion(db,company_id=case.company.id,request_id=req.id,actor_id=case.reviewer.id)
        assert before==await _rows(db,case.company.id,HISTORY+(Application,Revision,Review))


@pytest.mark.parametrize('new_application,actual,expected',[(False,True,'unchanged PSP entitlement'),(True,False,'assigned work schedule')])
async def test_missing_new_application_or_native_work_calendar_cannot_invent_source(expansion_engine,new_application,actual,expected):
    async with AsyncSession(expansion_engine,expire_on_commit=False) as db:
        case=await expanded_case(db,new_application=new_application,actual=actual)
        with pytest.raises(ValueError,match=expected):
            await request_employment_expansion(db,company_id=case.company.id,data=command(case),actor_id=case.creator.id)
        assert await db.scalar(select(Request.id).where(Request.company_id==case.company.id)) is None


async def test_independent_reviewer_and_stale_native_salary_evidence_are_required(expansion_engine):
    async with AsyncSession(expansion_engine,expire_on_commit=False) as db:
        case=await expanded_case(db)
        req=await request_employment_expansion(db,company_id=case.company.id,data=command(case),actor_id=case.creator.id);await db.commit()
        with pytest.raises(EmploymentExpansionError,match='Independent'):
            await apply_employment_expansion(db,company_id=case.company.id,request_id=req.id,actor_id=case.creator.id)
        attendance=await db.scalar(select(AttendanceRecord).where(AttendanceRecord.company_id==case.company.id,AttendanceRecord.employment_contract_id==case.peer.id).order_by(AttendanceRecord.id))
        attendance.note='SYNTHETIC independently changed actual documentary source';await db.commit()
        with pytest.raises(EmploymentExpansionError,match='changed since request'):
            await apply_employment_expansion(db,company_id=case.company.id,request_id=req.id,actor_id=case.reviewer.id)
        assert await db.scalar(select(Review.id).where(Review.company_id==case.company.id)) is None


async def test_direct_sql_rehashed_fake_attendance_and_late_history_writes_are_blocked(expansion_engine):
    async with AsyncSession(expansion_engine,expire_on_commit=False) as db:
        case=await expanded_case(db)
        req=await request_employment_expansion(db,company_id=case.company.id,data=command(case),actor_id=case.creator.id)
        source=deepcopy(req.source_snapshot);proof=source['fresh_salary_sources'][0]
        proof['attendance'][0]['worked_minutes']+=60;proof['source_sha256']=source_hash({k:v for k,v in proof.items() if k!='source_sha256'})
        payload=dict(req.payload,request_key='SYNTHETIC-REHASHED-TAMPER')
        with pytest.raises(DBAPIError):
            async with db.begin_nested():
                db.add(Request(company_id=req.company_id,employee_id=req.employee_id,payroll_period_id=req.payroll_period_id,calculation_id=req.calculation_id,
                    request_key=payload['request_key'],fingerprint=source_hash(payload),payload=payload,source_snapshot=source,source_sha256=source_hash(source),created_by=req.created_by))
                await db.flush()
        await db.commit()
        await apply_employment_expansion(db,company_id=case.company.id,request_id=req.id,actor_id=case.reviewer.id);await db.commit()
        with pytest.raises(DBAPIError,match='append-only'):
            async with db.begin_nested():await db.execute(update(Request).where(Request.id==req.id).values(source_sha256='0'*64))


async def test_failure_after_new_taxes_rolls_back_every_new_input_and_financial_row(expansion_engine,monkeypatch):
    import app.services.payroll_accounting_service as accounting
    async with AsyncSession(expansion_engine,expire_on_commit=False) as db:
        case=await expanded_case(db)
        req=await request_employment_expansion(db,company_id=case.company.id,data=command(case),actor_id=case.creator.id);await db.commit()
        before=await _rows(db,case.company.id,HISTORY+(Application,Revision,Review))
        async def fail(*args,**kwargs):raise ValueError('SYNTHETIC failure before fresh full accrual')
        monkeypatch.setattr(accounting,'generate_and_post_payroll_journal_entry',fail)
        with pytest.raises(ValueError,match='SYNTHETIC failure'):
            await apply_employment_expansion(db,company_id=case.company.id,request_id=req.id,actor_id=case.reviewer.id)
        assert before==await _rows(db,case.company.id,HISTORY+(Application,Revision,Review))


async def test_sql_cannot_commit_employment_application_without_review_or_complete_outputs(expansion_engine):
    async with AsyncSession(expansion_engine,expire_on_commit=False) as db:
        case=await expanded_case(db)
        req=await request_employment_expansion(db,company_id=case.company.id,data=command(case),actor_id=case.creator.id);await db.commit()
        with pytest.raises(DBAPIError,match='review'):
            async with db.begin_nested():
                db.add(Application(company_id=case.company.id,source_kind='employment',original_sick_id=None,replacement_sick_id=None,
                    payroll_calculation_ids=[case.calculations[0].id],source_replacements={},request_key='employment:'+str(req.id),
                    request_fingerprint=req.fingerprint,reason=req.payload['reason'],correction_date=CORRECTION,created_by=case.creator.id))
                await db.flush();await db.execute(text('SET CONSTRAINTS ALL IMMEDIATE'))
        assert await db.scalar(select(Review.id).where(Review.company_id==case.company.id)) is None


async def test_competing_review_cannot_reapply_superseded_original_month(expansion_engine):
    async with AsyncSession(expansion_engine,expire_on_commit=False) as db:
        case=await expanded_case(db)
        first=await request_employment_expansion(db,company_id=case.company.id,data=command(case,'SYNTHETIC-REQUEST-ONE'),actor_id=case.creator.id)
        second=await request_employment_expansion(db,company_id=case.company.id,data=command(case,'SYNTHETIC-REQUEST-TWO'),actor_id=case.creator.id)
        await db.commit()
        await apply_employment_expansion(db,company_id=case.company.id,request_id=first.id,actor_id=case.reviewer.id);await db.commit()
        before=await _rows(db,case.company.id,HISTORY+(Application,Revision,Review))
        with pytest.raises(ValueError):
            await apply_employment_expansion(db,company_id=case.company.id,request_id=second.id,actor_id=case.reviewer.id)
        assert before==await _rows(db,case.company.id,HISTORY+(Application,Revision,Review))
