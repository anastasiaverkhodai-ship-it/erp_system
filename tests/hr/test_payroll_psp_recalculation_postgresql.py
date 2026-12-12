"""Next PSP-only batch gate draft. All fixtures are explicitly SYNTHETIC.

No tests in this file have been executed. Requires the real additive lifecycle
and recalculation guards; do not replace them with metadata-only checks.
"""
import os
import asyncio
from copy import deepcopy
from datetime import UTC, date, datetime
from decimal import Decimal as D
from uuid import uuid4
import pytest
import pytest_asyncio
from sqlalchemy import select, func, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from test_employee_foundation import employee_engine
from test_payroll_psp_claims_postgresql import psp_engine, setup_case, doc, claim_input, register_claim, approve
from test_payroll_psp_monthly_postgresql import assess
from test_payroll_tax_policy_corrections_postgresql import tax_engine, _install_guard_migration, _rows, HISTORY_MODELS
from app.models.employee_salary_rate import EmployeeSalaryRate
from app.models.payroll import PayrollPeriod, PayrollInput, PayrollInputSalarySlice, PayrollCalculation
from app.models.payroll_statutory import PayrollStatutoryComponent as Component, PayrollStatutoryResult as Result
from app.models.payroll_tax import PayrollEmployeeTaxProfile as Profile, PayrollStatutoryBaseRule as Rule
from app.models.payroll_sick_correction_application import PayrollSickCorrectionApplication as Application
from app.models.bank_account import BankAccount
from app.models.account import Account
from app.models.accounting_period import AccountingPeriod
from app.models.payroll_psp import PayrollPSPMonthlyDecision as Decision, PayrollCalculationPSPBinding as Binding
from app.models.payroll_tax_policy_correction import PayrollTaxPolicyCorrectionRequest as Request
from app.services.payroll_calculation_service import calculate_payroll_input
from app.services.payroll_accounting_service import generate_and_post_payroll_journal_entry
from app.services.payroll_psp_claim_service import create_psp_claim
from app.services.payroll_statutory_service import create_statutory_rate
from app.services.payroll_disbursement_service import create_payroll_disbursement, generate_and_post_payroll_disbursement_journal
from app.services.payroll_psp_recalculation_service import request_psp_recalculation, apply_psp_recalculation
from app.services.payroll_tax_policy_correction_service import apply_tax_policy_correction
from app.services.payroll_tax_policy_correction_source import TaxPolicyCorrectionError, source_hash

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(os.getenv('RUN_POSTGRES_E2E') != '1',
                                                   reason='Disposable PostgreSQL required')]


@pytest_asyncio.fixture
async def recalculation_engine(psp_engine):
    await _install_guard_migration(psp_engine, 'p13psprecalc261208_psp_recalculation.py')
    yield psp_engine


async def _financial_setup(db, case, *, paid, ended_on):
    case.employee.payment_iban='UA213223130000026007233566001'
    accounts={}
    for code in ('92','94','378','66','64','65','311'):
        kind='expense' if code in ('92','94') else 'asset' if code in ('378','311') else 'liability'
        row=Account(company_id=case.company.id,code=code,name='SYNTHETIC PSP batch '+code,account_type=kind,
            normal_balance='credit' if kind=='liability' else 'debit',is_postable=True,is_system=True,is_active=True)
        db.add(row);await db.flush();accounts[code]=row.id
    for period in case.periods:
        db.add(AccountingPeriod(company_id=case.company.id,year=2026,month=period.month,
            start_date=period.start_date,end_date=period.end_date,status='open',is_locked=False))
    bank=BankAccount(company_id=case.company.id,name='SYNTHETIC PSP batch bank',account_number=uuid4().hex,
        currency_code='UAH',accounting_account_id=accounts['311'],is_active=True)
    db.add(bank);await db.flush();case.results=[];case.payments=[]
    for calc,period in zip(case.calculations,case.periods):
        result=await assess(db,case,calc);case.results.append(result)
        actual_date=min(period.end_date,ended_on) if ended_on else period.end_date
        await generate_and_post_payroll_journal_entry(db,company_id=case.company.id,
            payroll_calculation_id=calc.id,created_by=case.creator.id,posting_date=actual_date)
        if paid:
            payment=await create_payroll_disbursement(db,company_id=case.company.id,
                payroll_calculation_id=calc.id,bank_account_id=bank.id,amount=result.net_amount,
                payment_date=actual_date,created_by=case.creator.id,
                request_key='SYNTHETIC-PSP-BATCH-PAID-'+str(calc.id))
            await generate_and_post_payroll_disbursement_journal(db,company_id=case.company.id,
                payroll_disbursement_id=payment.id,created_by=case.creator.id)
            case.payments.append(payment)


async def seed_two_months(db, *, paid, months=((9,30),(10,31)), ended_on=None, initial_claim=False,
                          final_minutes=1920):
    case = await setup_case(db)
    case.contract.start_date = date(2026, 9, 1)  # initial fixture fact before any frozen income exists
    case.contract.work_arrangement = 'part_time'
    if ended_on:
        case.contract.status='ended';case.contract.end_date=ended_on
    rate = EmployeeSalaryRate(company_id=case.company.id, employment_contract_id=case.contract.id,
        rate_type='monthly', amount=22000, currency_code='UAH', effective_from=date(2026, 9, 1),
        created_by=case.creator.id)
    db.add(rate); await db.flush()
    case.calculations, case.periods = [], []
    for month, last in months:
        start, end = date(2026, month, 1), date(2026, month, last)
        period = PayrollPeriod(company_id=case.company.id, year=2026, month=month,
            start_date=start, end_date=end, status='draft', created_by=case.creator.id)
        db.add(period); await db.flush()
        minutes = final_minutes if month == months[-1][0] else 1920
        inp = PayrollInput(company_id=case.company.id, payroll_period_id=period.id,
            employment_contract_id=case.contract.id, monthly_norm_minutes=10560,
            scheduled_minutes=minutes, worked_minutes=minutes, created_by=case.creator.id)
        db.add(inp); await db.flush()
        db.add(PayrollInputSalarySlice(company_id=case.company.id, payroll_input_id=inp.id,
            salary_rate_id=rate.id, salary_rate_type='monthly', salary_rate_amount=22000,
            currency_code='UAH', effective_from=start, effective_to=min(end,ended_on) if ended_on else end,
            scheduled_minutes=minutes, worked_minutes=minutes))
        await db.flush()
        period.status='finalized'; period.finalized_by=case.creator.id; period.finalized_at=datetime.now(UTC)
        await db.flush()
        case.calculations.append(await calculate_payroll_input(db, company_id=case.company.id,
            payroll_input_id=inp.id, calculated_by=case.creator.id, minimum_wage_context={
                'full_time_norm_minutes':10560, 'norm_reference':'SYNTHETIC reviewed calendar'}))
        case.periods.append(period)
    for component, amount in ((Component.PERSONAL_INCOME_TAX,'.18'), (Component.MILITARY_LEVY,'.05'),
                              (Component.UNIFIED_SOCIAL_CONTRIBUTION,'.22')):
        await create_statutory_rate(db, company_id=case.company.id, component=component, rate=D(amount),
            effective_from=date(2026,9,1), effective_to=None, actor_user_id=case.creator.id)
    if initial_claim:
        case.company.edrpou='12345678'
        case.employee.tax_number='1234567890'
        application = await doc(db,case,issued=date(2026,9,1),received=date(2026,9,1))
        case.claim = await register_claim(db,case,application)
        await approve(db,case,case.claim)
    await _financial_setup(db,case,paid=paid,ended_on=ended_on)
    if initial_claim:
        await db.commit()
        return case
    # Freeze the original no-claim payroll before the later claim is received.
    # Deferred source guards must still reject stale facts within one transaction.
    await db.commit()
    application = await doc(db,case,issued=date(2026,9,1),received=date(2026,9,1))
    case.claim = await register_claim(db,case,application)
    await approve(db,case,case.claim)
    await db.commit()
    return case


def command(case):
    return dict(employee_id=case.employee.id, request_key='SYNTHETIC-PSP-ONLY-BATCH',
        reason='SYNTHETIC actual reviewed claim correcting both payroll months', correction_date='2026-10-31',
        trigger=dict(kind='claim_revision', tax_year=2026, through_month='2026-10-01',
            payroll_period_ids=sorted(period.id for period in case.periods), claim_id=case.claim.id))


@pytest.mark.parametrize('paid',[False,True])
async def test_two_month_claim_recalculation_changes_taxes_without_inventing_policies(recalculation_engine,paid):
    async with AsyncSession(recalculation_engine,expire_on_commit=False) as db:
        case=await seed_two_months(db,paid=paid)
        before=await _rows(db,case.company.id,HISTORY_MODELS)
        requests=await request_psp_recalculation(db,company_id=case.company.id,data=command(case),actor_id=case.creator.id)
        assert len(requests)==2 and all(row.payload['changes']=={'profiles':[],'rules':[]} for row in requests)
        applications=await apply_psp_recalculation(db,company_id=case.company.id,
            anchor_request_id=requests[0].id,actor_id=case.reviewer.id)
        await db.commit()
        assert len(applications)==2
        for app in applications:
            result=await db.scalar(select(Result).where(Result.payroll_calculation_id==app.payroll_calculation_ids[0]))
            assert result.net_amount==D('3379.52')
        assert await db.scalar(select(func.count()).select_from(Profile).where(Profile.company_id==case.company.id))==0
        assert await db.scalar(select(func.count()).select_from(Rule).where(Rule.company_id==case.company.id))==0
        after=await _rows(db,case.company.id,HISTORY_MODELS)
        assert all(all(row in after[table] for row in rows) for table,rows in before.items())
        assert [app.id for app in await apply_psp_recalculation(db,company_id=case.company.id,
            anchor_request_id=requests[1].id,actor_id=case.reviewer.id)]==[app.id for app in applications]


async def test_existing_monthly_apply_cannot_commit_only_part_of_mandatory_batch(recalculation_engine):
    async with AsyncSession(recalculation_engine,expire_on_commit=False) as db:
        case=await seed_two_months(db,paid=False)
        requests=await request_psp_recalculation(db,company_id=case.company.id,data=command(case),actor_id=case.creator.id)
        await db.commit()
        with pytest.raises(DBAPIError):
            async with db.begin_nested():
                await apply_tax_policy_correction(db,company_id=case.company.id,request_id=requests[0].id,
                                                  actor_id=case.reviewer.id)
                await db.execute(text('SET CONSTRAINTS ALL IMMEDIATE'))
        assert await db.scalar(select(func.count()).select_from(Application).where(Application.company_id==case.company.id))==0


async def test_last_month_failure_rolls_back_first_month_actual_financial_application(recalculation_engine,monkeypatch):
    import app.services.payroll_tax_policy_correction_service as monthly
    async with AsyncSession(recalculation_engine,expire_on_commit=False) as db:
        case=await seed_two_months(db,paid=True)
        requests=await request_psp_recalculation(db,company_id=case.company.id,data=command(case),actor_id=case.creator.id)
        await db.commit()
        before=await _rows(db,case.company.id,HISTORY_MODELS)
        original=monthly.apply_tax_policy_correction
        calls=[]
        async def fail_second(*args,**kwargs):
            calls.append(kwargs['request_id'])
            if len(calls)==2:
                raise RuntimeError('SYNTHETIC failure after first real month application')
            return await original(*args,**kwargs)
        monkeypatch.setattr(monthly,'apply_tax_policy_correction',fail_second)
        with pytest.raises(RuntimeError,match='SYNTHETIC failure'):
            await apply_psp_recalculation(db,company_id=case.company.id,
                anchor_request_id=requests[0].id,actor_id=case.reviewer.id)
        assert len(calls)==2
        assert await _rows(db,case.company.id,HISTORY_MODELS)==before
        assert await db.scalar(select(func.count()).select_from(Application).where(Application.company_id==case.company.id))==0


async def test_omitted_earlier_employed_month_and_self_review_are_rejected(recalculation_engine):
    async with AsyncSession(recalculation_engine,expire_on_commit=False) as db:
        case=await seed_two_months(db,paid=False)
        shortened=command(case); shortened['trigger']['payroll_period_ids']=shortened['trigger']['payroll_period_ids'][1:]
        with pytest.raises(TaxPolicyCorrectionError,match='every employed calendar month'):
            await request_psp_recalculation(db,company_id=case.company.id,data=shortened,actor_id=case.creator.id)
        requests=await request_psp_recalculation(db,company_id=case.company.id,data=command(case),actor_id=case.creator.id)
        with pytest.raises(TaxPolicyCorrectionError,match='Independent reviewer'):
            await apply_psp_recalculation(db,company_id=case.company.id,
                anchor_request_id=requests[0].id,actor_id=case.creator.id)


@pytest.mark.parametrize('kind',['annual','employer_change','termination'])
async def test_every_mandatory_trigger_uses_native_source_and_all_actual_months(recalculation_engine,kind):
    async with AsyncSession(recalculation_engine,expire_on_commit=False) as db:
        months=((9,30),(10,31),(11,30),(12,31)) if kind=='annual' else ((9,30),(10,31))
        ending=date(2026,10,15) if kind=='termination' else None
        case=await seed_two_months(db,paid=True,months=months,ended_on=ending)
        data=command(case)
        trigger=dict(kind=kind,tax_year=2026,through_month='2026-12-01' if kind=='annual' else '2026-10-01',
            payroll_period_ids=sorted(period.id for period in case.periods))
        if kind=='annual':
            data['correction_date']='2026-12-31'
        elif kind=='termination':
            data['correction_date']=ending.isoformat();trigger['employment_contract_id']=case.contract.id
        else:
            instruction=await doc(db,case,issued=date(2026,10,29),received=date(2026,10,29),
                valid_from=date(2026,11,1),content=b'SYNTHETIC signed instruction: stop PSP from November 2026')
            withdrawal=claim_input(instruction,parent=case.claim.id,kind='withdrawal')
            withdrawal.facts.employer_elected=False
            claim=await create_psp_claim(db,company_id=case.company.id,employee_id=case.employee.id,
                data=withdrawal,actor_id=case.creator.id)
            await approve(db,case,claim,month=date(2026,10,1));await db.commit()
            trigger['claim_id']=claim.id
        data['trigger']=trigger
        history=await _rows(db,case.company.id,(*HISTORY_MODELS,Decision,Binding))
        requested=await request_psp_recalculation(db,company_id=case.company.id,data=data,actor_id=case.creator.id)
        await db.commit()  # Pending batches are legitimate; no review/application is required yet.
        assert len(requested)==len(months)
        for request in requested:
            assert request.payload['changes']==dict(profiles=[],rules=[])
            assert request.payload['recalculation_basis']['command']['trigger']['kind']==kind
        applied=await apply_psp_recalculation(db,company_id=case.company.id,
            anchor_request_id=requested[-1].id,actor_id=case.reviewer.id)
        await db.commit()
        assert len(applied)==len(months)
        assert {app.correction_date.isoformat() for app in applied}=={data['correction_date']}
        for app in applied:
            result=await db.scalar(select(Result).where(Result.payroll_calculation_id==app.payroll_calculation_ids[0]))
            assert result.net_amount==D('3379.52')
        after=await _rows(db,case.company.id,(*HISTORY_MODELS,Decision,Binding))
        assert all(all(row in after[table] for row in rows) for table,rows in history.items())
        assert await db.scalar(select(func.count()).select_from(Profile).where(Profile.company_id==case.company.id))==0
        assert await db.scalar(select(func.count()).select_from(Rule).where(Rule.company_id==case.company.id))==0


@pytest.mark.parametrize('field',['correction_date','trigger_date','through_month'])
async def test_direct_sql_cannot_replace_typed_batch_dates_with_null(recalculation_engine,field):
    async with AsyncSession(recalculation_engine,expire_on_commit=False) as db:
        case=await seed_two_months(db,paid=False)
        requested=await request_psp_recalculation(db,company_id=case.company.id,data=command(case),actor_id=case.creator.id)
        original=requested[0];await db.commit()
        payload=deepcopy(original.payload);basis=payload['recalculation_basis'];cmd=basis['command']
        cmd['request_key']='SYNTHETIC-NULL-'+field
        payload['request_key']=cmd['request_key']+':psp:'+str(original.payroll_period_id)
        payload['evidence_reference']='PCU169:claim_revision:'+cmd['request_key']
        if field=='correction_date':cmd[field]=payload[field]=None
        elif field=='trigger_date':basis[field]=payload['evidence_date']=None
        else:cmd['trigger'][field]=None
        with pytest.raises(DBAPIError):
            async with db.begin_nested():
                db.add(Request(company_id=original.company_id,employee_id=original.employee_id,
                    payroll_period_id=original.payroll_period_id,calculation_id=original.calculation_id,
                    request_key=payload['request_key'],fingerprint=source_hash(payload),payload=payload,
                    source_snapshot=original.source_snapshot,source_sha256=original.source_sha256,
                    parent_scope_id=original.parent_scope_id,created_by=case.creator.id))
                await db.flush()


async def test_concurrent_exact_batch_request_and_review_are_idempotent(recalculation_engine):
    async with AsyncSession(recalculation_engine,expire_on_commit=False) as db:
        case=await seed_two_months(db,paid=True)
        company,creator,reviewer=case.company.id,case.creator.id,case.reviewer.id
        data=command(case)
    async def request_once():
        async with AsyncSession(recalculation_engine,expire_on_commit=False) as db:
            rows=await request_psp_recalculation(db,company_id=company,data=data,actor_id=creator)
            await db.commit();return [row.id for row in rows]
    first,second=await asyncio.gather(request_once(),request_once())
    assert first==second and len(first)==2
    async def apply_once():
        async with AsyncSession(recalculation_engine,expire_on_commit=False) as db:
            rows=await apply_psp_recalculation(db,company_id=company,anchor_request_id=first[0],actor_id=reviewer)
            await db.commit();return [row.id for row in rows]
    left,right=await asyncio.gather(apply_once(),apply_once())
    assert left==right and len(left)==2
