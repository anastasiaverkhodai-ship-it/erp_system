"""Two paid months, two independent receipts and recovery from a third earning."""
from copy import deepcopy
from datetime import date
from decimal import Decimal as D

import pytest
import pytest_asyncio
from sqlalchemy import select, func
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.bank_account import BankAccount
from app.models.payroll_psp_recovery import PayrollPSPRecoveryEvent as Event
from app.models.payroll_disbursement import PayrollDisbursement as Payment
from app.models.payroll_paid_income import PayrollPaidIncome
from app.schemas.payroll_psp_recovery import RecoveryCaseCreate, RecoveryCollectionCreate, RecoveryReviewCreate
from app.services.payroll_psp_recovery_service import request_recovery_case, review_recovery_case, recovery_position
from app.services.payroll_psp_recovery_collection import collect_recovery_from_salary
from app.services.payroll_psp_recalculation_service import request_psp_recalculation, apply_psp_recalculation
from app.services.payroll_employee_balance_service import employee_payroll_balance
from test_employee_foundation import employee_engine
from test_payroll_tax_policy_corrections_postgresql import tax_engine, _install_guard_migration
from test_payroll_psp_claims_postgresql import psp_engine, doc, approve
from test_payroll_income_classification_postgresql import classification_engine, minimum_month_engine
from test_payroll_psp_lifecycle_postgresql import withdraw
from test_payroll_psp_recalculation_postgresql import seed_two_months, command
from test_payroll_psp_recovery_postgresql import recovery_engine, evidence
from test_payroll_psp_recovery_paid_postgresql import paid

from datetime import UTC,datetime
from app.models.payroll import PayrollPeriod,PayrollInput,PayrollInputSalarySlice
from app.models.employee_salary_rate import EmployeeSalaryRate
from app.models.accounting_period import AccountingPeriod
from app.services.payroll_calculation_service import calculate_payroll_input
from app.services.payroll_accounting_service import generate_and_post_payroll_journal_entry
from test_payroll_psp_monthly_postgresql import assess

pytestmark = pytest.mark.asyncio
ON = date(2026,10,31)
PAYDAY = date(2026,11,30)


@pytest_asyncio.fixture
async def batch_engine(recovery_engine):
    await _install_guard_migration(recovery_engine, 'p13recbatch261212_reviewed_batch_collection.py')
    yield recovery_engine


async def seed_batch(db, *, before_finalization=None, prior_cash=None, settle_both=True):
    c = await seed_two_months(db, paid=settle_both, initial_claim=True)
    if settle_both:
        assert [row.amount for row in c.payments] == [D('3379.52')] * 2
    else:
        assert not c.payments
    c.bank = await db.scalar(select(BankAccount).where(BankAccount.company_id==c.company.id))
    november=PayrollPeriod(company_id=c.company.id,year=2026,month=11,start_date=date(2026,11,1),end_date=date(2026,11,30),status='draft',created_by=c.creator.id)
    db.add(november);await db.flush()
    db.add(AccountingPeriod(company_id=c.company.id,year=2026,month=11,start_date=november.start_date,end_date=november.end_date,status='open',is_locked=False));await db.flush()
    if before_finalization is not None:
        await before_finalization(db, c, november)
    # A prior advance must truly precede recognition. An ordinary advance
    # after a reviewed debt cannot bypass the collection guard.
    assessed = date(2026, 11, 19) if before_finalization else ON
    statement = await doc(db,c,issued=date(2026,9,1),received=date(2026,9,1),valid_from=date(2026,9,1),
                          content=b'SYNTHETIC signed withdrawal from September')
    c.claim = await withdraw(db,c,statement,c.claim)
    await approve(db,c,c.claim,month=date(2026,9,1))
    await db.commit()
    if prior_cash is not None:
        # Post and commit the ordinary settlement before the native debt exists.
        from app.services.payroll_disbursement_service import (
            create_payroll_disbursement, generate_and_post_payroll_disbursement_journal,
        )
        assessed = PAYDAY
        await _post_november_income(db, c, november)
        c.partial = await create_payroll_disbursement(db, company_id=c.company.id,
            payroll_calculation_id=c.income_id, bank_account_id=c.bank.id, amount=prior_cash,
            payment_date=PAYDAY, created_by=c.creator.id, request_key='SYNTHETIC-PRIOR-PARTIAL')
        await generate_and_post_payroll_disbursement_journal(db, company_id=c.company.id,
            payroll_disbursement_id=c.partial.id, created_by=c.creator.id)
        await db.commit()
    requests = await request_psp_recalculation(db,company_id=c.company.id,data=dict(command(c),correction_date=assessed),actor_id=c.creator.id)
    await apply_psp_recalculation(db,company_id=c.company.id,anchor_request_id=requests[0].id,actor_id=c.reviewer.id)
    await db.commit()
    account = Account(company_id=c.company.id,code='377PSP',name='SYNTHETIC PSP account',account_type='asset',
                      normal_balance='debit',is_active=True,is_postable=True,is_system=False)
    db.add(account)
    await db.flush()
    receipts = []
    for period in c.periods:
        req = next(row for row in requests if row.payroll_period_id == period.id)
        receipt = await evidence(db,c,'actual_withholding',issued=ON,received=ON,facts=dict(
            payroll_period_id=period.id,original_calculation_ids=req.source_snapshot['calculation_ids'],
            actual_pit_withheld='420.48',withholding_date=period.end_date,issuer_employer_key='UA:12345678',
            source_transaction_references=['SYNTHETIC payroll receipt '+str(period.id)]))
        receipts.append(receipt.id)
    c.authority = await evidence(db,c,'collection_authority',issued=ON,received=ON,facts=dict(
        applicable_from=ON,applicable_to=None,legal_basis_reference='SYNTHETIC documented collection limit',
        maximum_percentage='20',aggregate_includes_other_deductions=True,taxable_post_tax_income_only=True,
        employee_receivable_account_id=account.id,penalty_liability_account_id=None,
        accounting_basis_reference='SYNTHETIC reviewed recognition and employee receivable policy',
        collection_base_mode='remaining_taxable_post_tax_income'))
    c.case = await request_recovery_case(db,company_id=c.company.id,data=RecoveryCaseCreate(
        employee_id=c.employee.id,kind='pcu_169_4_4',recalculation_anchor_request_id=requests[0].id,
        assessed_on=assessed,actual_withholding_evidence_ids=receipts,authority_evidence_id=c.authority.id,
        reason='SYNTHETIC complete actual PSP underpayment and documentary source',request_key='SYNTHETIC-BATCH-CASE'),
        actor_id=c.creator.id)
    await db.commit()
    await review_recovery_case(db,company_id=c.company.id,case_id=c.case.id,data=RecoveryReviewCreate(
        review_reference='SYNTHETIC independent debt and accounting review'),actor_id=c.reviewer.id)
    await db.commit()
    assert c.case.principal_amount == D('599.04')
    if prior_cash is None:
        await _post_november_income(db, c, november)
    return c


async def _post_november_income(db, c, november):
    period = november
    inp=PayrollInput(company_id=c.company.id,payroll_period_id=period.id,employment_contract_id=c.contract.id,monthly_norm_minutes=10560,scheduled_minutes=1920,worked_minutes=1920,created_by=c.creator.id)
    db.add(inp);await db.flush()
    rate=await db.scalar(select(EmployeeSalaryRate).where(EmployeeSalaryRate.company_id==c.company.id,EmployeeSalaryRate.employment_contract_id==c.contract.id))
    db.add(PayrollInputSalarySlice(company_id=c.company.id,payroll_input_id=inp.id,salary_rate_id=rate.id,salary_rate_type='monthly',salary_rate_amount=rate.amount,currency_code='UAH',effective_from=period.start_date,effective_to=period.end_date,scheduled_minutes=1920,worked_minutes=1920))
    await db.flush();period.status='finalized';period.finalized_by=c.creator.id;period.finalized_at=datetime.now(UTC);await db.flush()
    calc=await calculate_payroll_input(db,company_id=c.company.id,payroll_input_id=inp.id,calculated_by=c.creator.id,minimum_wage_context={'full_time_norm_minutes':10560,'norm_reference':'SYNTHETIC genuine reviewed November calendar'})
    result=await assess(db,c,calc);assert result.net_amount==D('3080')
    await generate_and_post_payroll_journal_entry(db,company_id=c.company.id,payroll_calculation_id=calc.id,created_by=c.creator.id,posting_date=period.end_date);await db.commit()
    c.income_id = calc.id


async def collect_batch(db,c,principal):
    return await collect_recovery_from_salary(db,company_id=c.company.id,case_id=c.case.id,
        data=RecoveryCollectionCreate(income_calculation_id=c.income_id,collection_date=PAYDAY,
            principal=principal,penalty='0',authority_evidence_id=c.authority.id,bank_account_id=c.bank.id,
            request_key='SYNTHETIC-TWO-MONTH-COLLECTION'),actor_id=c.reviewer.id)


@pytest.mark.parametrize('principal',['599.04','100.00'])
async def test_older_batch_preserves_paid_history_and_new_income_tax(batch_engine,principal):
    async with AsyncSession(batch_engine,expire_on_commit=False) as db:
        c = await seed_batch(db)
        old = (await db.scalars(select(PayrollPaidIncome).where(
            PayrollPaidIncome.company_id==c.company.id))).all()
        before = {row.id: row.snapshot_json for row in old}
        assert len(before) == 2
        event = await collect_batch(db,c,principal)
        await db.commit()
        body = await paid(db,event)
        assert body['allocation']==dict(gross='4000.00',pit='720.00',levy='200.00',net='3080.00')
        source = body['recovery_paid_source']
        target = source['debt_target']
        assert target['scope'] == 'other_earnings_batch_v1'
        assert target['same_income'] is False
        assert target['principal_assessed'] == '599.04'
        assert [x['principal_assessed'] for x in target['revisions']] == ['299.52'] * 2
        assert {x['payroll_period_id'] for x in target['revisions']} == {p.id for p in c.periods}
        assert source['result']['settlement']['recovery_other_income_principal']==principal
        assert (await db.get(Payment,event.disbursement_id)).amount==D('3080')-D(principal)
        for row in old:
            await db.refresh(row)
            assert row.snapshot_json == before[row.id]
        position = await recovery_position(db,company_id=c.company.id,case_id=c.case.id,as_of=PAYDAY)
        assert position[-1].principal_outstanding == D('599.04')-D(principal)
        balance = await employee_payroll_balance(db,company_id=c.company.id,employee_id=c.employee.id,as_of=PAYDAY)
        assert balance['complete'] and balance['balances'][0]['balance']==0


async def test_rehashed_missing_debt_member_cannot_commit(batch_engine,monkeypatch):
    import app.services.payroll_psp_recovery_paid_source as sources
    original = sources.capture_recovery_paid_source
    async with AsyncSession(batch_engine,expire_on_commit=False) as db:
        c = await seed_batch(db)
        cid = c.company.id

        async def forged(*args,**kwargs):
            proof = deepcopy(await original(*args,**kwargs))
            proof['debt_target']['revisions'].pop()
            return proof

        monkeypatch.setattr(sources,'capture_recovery_paid_source',forged)
        with pytest.raises(DBAPIError,match='original earning debt'):
            await collect_batch(db,c,'100.00')
            await db.commit()
        await db.rollback()
        for model,expected in [(Event,0),(Payment,2),(PayrollPaidIncome,2)]:
            assert await db.scalar(select(func.count()).select_from(model).where(model.company_id==cid)) == expected
