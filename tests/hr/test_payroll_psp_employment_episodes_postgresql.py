"""Synthetic native employment episode acceptance; isolated PostgreSQL only.

Actual additive SQL is installed. No direct approve/binding rows or disabled
guards. The separate full-chain migration gate verifies runtime ACL/cutover.
"""
import os
from copy import deepcopy
from datetime import UTC, date, datetime
from decimal import Decimal as D
import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from test_employee_foundation import employee_engine
from test_payroll_psp_claims_postgresql import psp_engine, setup_case, doc, register_claim, approve, load, calculate
from test_payroll_psp_lifecycle_postgresql import psp_lifecycle_engine
from test_payroll_tax_policy_corrections_postgresql import tax_engine, _install_guard_migration
from test_payroll_psp_monthly_postgresql import assess
from app.models.employment_contract import EmploymentContract
from app.models.employee_salary_rate import EmployeeSalaryRate
from app.models.payroll import PayrollPeriod, PayrollInput, PayrollInputSalarySlice
from app.models.payroll_psp import PayrollPSPMonthlyDecision as Decision, PayrollCalculationPSPBinding as Binding
from app.models.payroll_statutory import PayrollStatutoryComponent as Component, PayrollStatutoryResultLine as TaxLine
from app.services.payroll_calculation_service import calculate_payroll_input
from app.services.payroll_statutory_service import create_statutory_rate, PayrollStatutoryValidationError
from app.services.payroll_psp_claim_context import load_approved_psp_claim_context
from app.services.payroll_psp_monthly_service import monthly_source, decision_allocations
from app.services.payroll_dated_employee_statutory import dated_employee_plan
from app.services.payroll_psp_resolver import PSPBlocked
from app.services.payroll_psp_catalog_binding import NORMATIVE_VERSION, NORMATIVE_MANIFEST_SHA256
from app.services.payroll_tax_policy_correction_source import canonical, source_hash, TaxPolicyCorrectionError
from app.schemas.payroll_psp_recalculation import PSPRecalculationCreate
from app.services.payroll_psp_recalculation_service import trigger_date

pytestmark=[pytest.mark.asyncio,pytest.mark.skipif(os.getenv('RUN_POSTGRES_E2E')!='1',reason='Disposable PostgreSQL required')]
MONTH=date(2026,9,1)


@pytest_asyncio.fixture
async def episode_engine(psp_lifecycle_engine):
    await _install_guard_migration(psp_lifecycle_engine,'p13pspepi261208_employment_episodes.py')
    yield psp_lifecycle_engine


async def seed_episode(db, *, same_month=False, new_application=True, event=True, continuing=False):
    case=await setup_case(db)
    end=date(2026,9,10) if same_month else date(2026,8,10)
    start=date(2026,9,20) if same_month else MONTH
    case.contract.start_date=date(2026,1,1)
    case.contract.status='ended';case.contract.end_date=end;case.contract.work_arrangement='part_time'
    peer=EmploymentContract(company_id=case.company.id,employee_id=case.employee.id,
        contract_number='SYNTHETIC-REEMPLOYMENT',contract_type='standard',employment_kind='internal_secondary' if continuing else 'primary',
        work_arrangement='part_time',start_date=date(2026,1,1) if continuing else start,
        status='active',created_by=case.creator.id)
    db.add(peer);await db.flush();case.peer=peer
    application=await doc(db,case)
    original=await register_claim(db,case,application);await approve(db,case,original)
    previous=original;events=[]
    if event:
        evidence=await doc(db,case,issued=end,received=end,content=b'SYNTHETIC documented employer termination')
        events=[dict(kind='employment_termination',occurred_on=end,subject_key='employee',document_ids=[evidence.id])]
        previous=await register_claim(db,case,application,parent=original.id,kind='status_event',received=end,events=events)
        await approve(db,case,previous)
    if new_application:
        application=await doc(db,case,issued=start,received=start,content=b'SYNTHETIC new employment PSP election')
        previous=await register_claim(db,case,application,parent=previous.id,kind='change',events=events)
        await approve(db,case,previous)
    case.claim=previous
    period=PayrollPeriod(company_id=case.company.id,year=2026,month=9,start_date=MONTH,end_date=date(2026,9,30),
        status='draft',created_by=case.creator.id)
    db.add(period);await db.flush();case.period=period
    contracts=[case.contract,peer] if same_month else [peer]
    inputs=[]
    for contract in contracts:
        minutes=960 if same_month else 1920
        rate=EmployeeSalaryRate(company_id=case.company.id,employment_contract_id=contract.id,
            rate_type='monthly',amount=22000,currency_code='UAH',effective_from=contract.start_date,created_by=case.creator.id)
        inp=PayrollInput(company_id=case.company.id,payroll_period_id=period.id,employment_contract_id=contract.id,
            monthly_norm_minutes=10560,scheduled_minutes=minutes,worked_minutes=minutes,created_by=case.creator.id)
        db.add_all([rate,inp]);await db.flush()
        db.add(PayrollInputSalarySlice(company_id=case.company.id,payroll_input_id=inp.id,salary_rate_id=rate.id,
            salary_rate_type='monthly',salary_rate_amount=22000,currency_code='UAH',
            effective_from=max(MONTH,contract.start_date),effective_to=min(period.end_date,contract.end_date) if contract.end_date else period.end_date,
            scheduled_minutes=minutes,worked_minutes=minutes))
        inputs.append(inp)
    await db.flush();period.status='finalized';period.finalized_by=case.creator.id;period.finalized_at=datetime.now(UTC)
    await db.flush();case.calculations=[]
    for inp in inputs:
        case.calculations.append(await calculate_payroll_input(db,company_id=case.company.id,payroll_input_id=inp.id,
            calculated_by=case.creator.id,minimum_wage_context={'full_time_norm_minutes':10560,
                'norm_reference':'SYNTHETIC verified calendar'}))
    for component,rate in [(Component.PERSONAL_INCOME_TAX,'.18'),(Component.MILITARY_LEVY,'.05'),(Component.UNIFIED_SOCIAL_CONTRIBUTION,'.22')]:
        await create_statutory_rate(db,company_id=case.company.id,component=component,rate=D(rate),
            effective_from=date(2026,1,1),effective_to=None,actor_user_id=case.creator.id)
    await db.commit()
    return case


async def parity(db,case):
    native=await load_approved_psp_claim_context(db,company_id=case.company.id,employee_id=case.employee.id,income_month=MONTH)
    sql=await db.scalar(text('SELECT erp_psp_claim_context(:co,:emp,:month)'),
        {'co':case.company.id,'emp':case.employee.id,'month':MONTH})
    assert sql==canonical(native.proof)
    return native


@pytest.mark.parametrize('same_month',[False,True])
async def test_real_native_rehire_pays_one_psp_and_preserves_termination(episode_engine,same_month):
    async with AsyncSession(episode_engine,expire_on_commit=False) as db:
        case=await seed_episode(db,same_month=same_month)
        context=await parity(db,case)
        assert context.proof['schema']=='psp-approved-claim-context-v3'
        assert len(context.proof['lifecycle_events'])==1
        for calc in reversed(case.calculations):
            await assess(db,case,calc);await db.commit()
        decision=await db.scalar(select(Decision).where(Decision.company_id==case.company.id))
        assert D(decision.decision['entitlement']['applied'])==D(1664)
        assert D(decision.decision['entitlement']['eligible_wage'])==D(4000)
        assert decision.source_snapshot['claim']==canonical(context.proof)
        pits=list((await db.scalars(select(TaxLine).where(TaxLine.company_id==case.company.id,
            TaxLine.component=='personal_income_tax'))).all())
        assert sum(row.benefit_amount_applied for row in pits)==D(1664)
        assert sum(row.amount for row in pits)==D('420.48')
        assert len((await db.scalars(select(Binding).where(Binding.company_id==case.company.id))).all())==len(case.calculations)


@pytest.mark.parametrize('event',[False,True])
async def test_rehire_old_application_is_not_implicitly_reused(episode_engine,event):
    async with AsyncSession(episode_engine,expire_on_commit=False) as db:
        case=await seed_episode(db,new_application=False,event=event)
        context=await parity(db,case)
        assert context.proof['employment_episode']['not_applied_reason']=='REEMPLOYMENT_REQUIRES_NEW_APPROVED_APPLICATION'
        await assess(db,case,case.calculations[0]);await db.commit()
        decision=await db.scalar(select(Decision).where(Decision.company_id==case.company.id))
        assert D(decision.decision['entitlement']['applied'])==0


async def test_partial_contract_end_does_not_stop_employer_psp_or_allow_final_trigger(episode_engine):
    async with AsyncSession(episode_engine,expire_on_commit=False) as db:
        case=await seed_episode(db,new_application=False,event=False,continuing=True)
        context=await parity(db,case)
        assert context.proof['schema']=='psp-approved-claim-context-v1'
        assert 'employment_episode' not in context.proof
        await assess(db,case,case.calculations[0]);await db.commit()
        assert calculate(case,context.verified_claim).applied==D(1664)
        command=PSPRecalculationCreate(employee_id=case.employee.id,request_key='SYNTHETIC-PARTIAL-END',
            reason='SYNTHETIC incomplete employer termination',correction_date='2026-09-30',
            trigger=dict(kind='termination',tax_year=2026,through_month='2026-08-01',
                payroll_period_ids=[case.period.id],employment_contract_id=case.contract.id))
        with pytest.raises(TaxPolicyCorrectionError,match='simultaneous'):
            await trigger_date(db,company_id=case.company.id,command=command,contracts=[case.contract,case.peer])


async def test_false_employer_termination_conflicting_with_internal_contract_is_blocked(episode_engine):
    async with AsyncSession(episode_engine,expire_on_commit=False) as db:
        case=await seed_episode(db,new_application=False,continuing=True)
        with pytest.raises(PSPBlocked,match='CONTRADICTS_NATIVE_CONTRACTS'):
            await load(db,case)
        with pytest.raises(DBAPIError,match='termination contradicts'):
            async with db.begin_nested():
                await db.scalar(text('SELECT erp_psp_claim_context(:co,:emp,:month)'),
                    {'co':case.company.id,'emp':case.employee.id,'month':MONTH})


async def test_sql_rejects_rehashed_forged_episode_context_before_bindings(episode_engine):
    async with AsyncSession(episode_engine,expire_on_commit=False) as db:
        case=await seed_episode(db)
        calculations,source,entitlement=await monthly_source(db,company_id=case.company.id,calculation=case.calculations[0])
        planned,plans=await dated_employee_plan(db,company_id=case.company.id,calculation=case.calculations[0],psp_entitlement=entitlement)
        body=dict(schema='payroll-psp-decision-v1',mode='AUTHORITATIVE_CLAIM',entitlement=entitlement,
            allocations=decision_allocations(planned,plans),normative_manifest_sha256=NORMATIVE_MANIFEST_SHA256)
        source=deepcopy(source);source['claim']['employment_episode']['selected_application_document_id']+=1000
        episode=source['claim']['employment_episode'];episode['source_sha256']=source_hash({k:v for k,v in episode.items() if k!='source_sha256'})
        with pytest.raises(DBAPIError):
            async with db.begin_nested():
                db.add(Decision(company_id=case.company.id,employee_id=case.employee.id,payroll_period_id=case.period.id,
                    income_month=MONTH,source_snapshot=source,source_scope_sha256=source_hash(source),decision=body,
                    decision_sha256=source_hash(body),normative_version=NORMATIVE_VERSION,
                    normative_manifest_sha256=NORMATIVE_MANIFEST_SHA256,created_by=case.creator.id))
                await db.flush()
        assert await db.scalar(select(Binding.id).where(Binding.company_id==case.company.id)) is None


async def test_same_month_new_higher_category_is_explicitly_unresolved(episode_engine):
    async with AsyncSession(episode_engine,expire_on_commit=False) as db:
        case=await seed_episode(db,same_month=True)
        application=await doc(db,case,issued=date(2026,9,25),received=date(2026,9,25))
        award=await doc(db,case,kind='qualified_award_book_or_competent_certificate',
            issued=date(2026,9,25),received=date(2026,9,25))
        changed=await register_claim(db,case,application,parent=case.claim.id,kind='change',
            grounds=[dict(category='highest_awards',status='hero_ukraine',document_ids=[award.id])],
            events=case.claim.payload['data']['facts']['events'])
        await approve(db,case,changed);await db.commit()
        with pytest.raises(PSPBlocked,match='CHANGED_ENTITLEMENT'):
            await load(db,case)
        with pytest.raises(DBAPIError,match='changed entitlement'):
            async with db.begin_nested():
                await db.scalar(text('SELECT erp_psp_claim_context(:co,:emp,:month)'),
                    {'co':case.company.id,'emp':case.employee.id,'month':MONTH})
