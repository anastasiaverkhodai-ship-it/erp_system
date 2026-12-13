"""Synthetic, independently funded PSP and enforcement scenarios in an isolated company."""
from datetime import date
from decimal import Decimal as D
import os

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.accounting_period import AccountingPeriod
from app.models.journal_entry import JournalEntry
from app.models.journal_entry_line import JournalEntryLine
from app.models.payroll import PayrollCalculation, PayrollPeriod
from app.models.payroll_deduction_execution import PayrollWithholdingBatch as Batch, PayrollWithholdingLine as Line
from app.models.payroll_disbursement import PayrollDisbursement as Payment
from app.models.payroll_paid_income import PayrollPaidIncome
from app.models.payroll_psp_recovery import PayrollPSPRecoveryEvent as Event
from app.models.payroll_statutory import PayrollStatutoryResult as Result
from app.schemas.payroll_psp_recovery import RecoveryReversalCreate, RecoveryCollectionCreate
from app.services.accounting_posting import AccountingPostingError
from app.services.payroll_deduction_execution_service import (
    DeductionExecutionError, execute_payment, recipient_balances,
)
from app.services.payroll_disbursement_service import (
    PayrollDisbursementSourceStateError, reverse_payroll_disbursement_journal,
)
from app.services.payroll_employee_balance_service import employee_payroll_balance
from app.services.payroll_psp_recovery_collection import collect_recovery_from_salary
from app.services.payroll_psp_recovery_plan import RecoveryError
from app.services.payroll_psp_recovery_reversal import reverse_recovery_event
from app.services.payroll_psp_recovery_service import recovery_position, require_separate_deduction_payment
from app.services.payroll_tax_policy_correction_source import snapshot_row
from test_payroll_deduction_execution_postgresql import authorize, protect, request
from test_payroll_psp_recovery_postgresql import (
    employee_engine, tax_engine, psp_engine, minimum_month_engine, classification_engine,
    recovery_engine, seed_recovery, collect, evidence, ON,
)
from test_payroll_psp_recovery_batch_postgresql import _post_november_income


pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.environ.get('RUN_POSTGRES_E2E') != '1', reason='Disposable PostgreSQL required')]
START = date(2026, 11, 1)
DAY = date(2026, 11, 30)
PRINCIPAL = D('299.52')


async def _prepare(db, principal):
    c = await seed_recovery(db)
    # This instrument only takes effect AFTER the September collection.
    c.recipient, c.assessment = await authorize(
        db, c.company, c.creator, c.contract, migrated=True, effective_from=START)
    await db.commit()
    c.event = await collect(db, c, principal)
    await db.commit()
    assert c.event.principal_amount == principal
    assert (await collect(db, c, principal)).id == c.event.id
    earlier = await db.get(Payment, c.event.disbursement_id)
    assert earlier.confirmed_at and earlier.amount + principal == D('3379.52')
    assert earlier.withheld_amount == 0
    scope = dict(company_id=c.company.id, year=2026, month=11, start_date=START, end_date=DAY)
    november = PayrollPeriod(**scope, status='draft', created_by=c.creator.id)
    db.add_all([november, AccountingPeriod(**scope, status='open', is_locked=False)])
    await db.flush()
    await _post_november_income(db, c, november)
    c.payroll = await db.get(PayrollCalculation, c.income_id)
    assert c.payroll.employment_contract_id == c.contract.id and c.replacement.id != c.income_id
    c.actor = dict(company_id=c.company.id, actor_id=c.creator.id)
    return c


def _command(c, key, amount, protected='0'):
    return request(c.payroll, c.bank, key, amount=D(amount), protected=D(protected)).model_copy(
        update={'payment_date': DAY})


async def _balance(db, c, paid, deductions, remaining):
    balance = await employee_payroll_balance(
        db, company_id=c.company.id, employee_id=c.employee.id, as_of=DAY)
    assert balance['complete'] and not balance['issues']
    row, = balance['balances']
    assert row['psp_principal_reclassified'] == row['psp_actual_collection'] == PRINCIPAL
    assert row['accrued_net'] == D('3379.52') + D('3080')
    assert row['paid_net'] == D('3080') + D(paid)
    assert row['deducted_amount'] == PRINCIPAL + D(deductions)
    assert row['balance'] == D(remaining)
    recipients = await recipient_balances(db, company_id=c.company.id, as_of=DAY)
    recipient, = recipients['recipients']
    assert recipient['withheld_amount'] == recipient['balance'] == D(deductions)


async def _history(db, c):
    return {model: [snapshot_row(item) for item in await db.scalars(
        select(model).where(model.company_id == c.company.id).order_by(model.id)
        .execution_options(populate_existing=True))]
        for model in (Result, Payment, PayrollPaidIncome, Event, Batch, Line, JournalEntry)}


async def _legs(db, entry_id):
    return sorted((await db.execute(select(Account.code, JournalEntryLine.debit, JournalEntryLine.credit)
        .join(Account, Account.id == JournalEntryLine.account_id)
        .where(JournalEntryLine.journal_entry_id == entry_id))).all())


async def test_separate_paid_income_partial_protected_retry_reversal_and_reissue(recovery_engine):
    await protect(recovery_engine)
    async with AsyncSession(recovery_engine, expire_on_commit=False) as db:
        c = await _prepare(db, PRINCIPAL)
        before = await _history(db, c)
        assert await _legs(db, c.event.journal_entry_id) == [('377PSP', 0, PRINCIPAL), ('66', PRINCIPAL, 0)]
        with pytest.raises(RecoveryError, match='same payment'):
            await require_separate_deduction_payment(
                db, company_id=c.company.id, employee_id=c.employee.id, payment_date=DAY,
                disbursement_id=c.event.disbursement_id)
        first = _command(c,'SYNTHETIC-FIRST','1000','100')
        batch = await execute_payment(db, **c.actor, data=first)
        await db.commit()
        assert batch.protected_amount == 100 and batch.withheld_amount == 180
        pay = await db.get(Payment, batch.disbursement_id)
        assert pay.confirmed_at and pay.amount == 820 and pay.withheld_amount == 180
        assert pay.id != c.event.disbursement_id
        posted = (await db.scalars(select(JournalEntry).where(
            JournalEntry.company_id == c.company.id, JournalEntry.payroll_disbursement_id == pay.id,
            JournalEntry.status == 'posted'))).one()
        assert await _legs(db, posted.id) == [('311', 0, 820), ('66', 1000, 0), ('6851', 0, 180)]
        await _balance(db,c,'820','180','2080')
        after_first = await _history(db, c)
        assert (await execute_payment(db, **c.actor, data=first)).id == batch.id
        with pytest.raises(DeductionExecutionError, match='different data'):
            await execute_payment(db, **c.actor, data=first.model_copy(update={'amount':D('1000.01')}))
        with pytest.raises(PayrollDisbursementSourceStateError, match='remaining'):
            await execute_payment(db, **c.actor, data=_command(c,'SYNTHETIC-EXCESS','2080.01'))
        assert await _history(db, c) == after_first
        final = _command(c,'SYNTHETIC-REST','2080')
        second = await execute_payment(db, **c.actor, data=final)
        await db.commit()
        assert second.withheld_amount == 416
        await _balance(db,c,'2484','596','0')
        journal = await db.scalar(select(JournalEntry).where(
            JournalEntry.company_id == c.company.id, JournalEntry.payroll_disbursement_id == second.disbursement_id,
            JournalEntry.status == 'posted'))
        undo = await reverse_payroll_disbursement_journal(db, company_id=c.company.id,
            payroll_disbursement_id=second.disbursement_id, reversal_date=DAY, reversed_by=c.creator.id)
        await db.commit()
        assert undo.reversal_of_id == journal.id
        assert await _legs(db, undo.id) == [('311', 1664, 0), ('66', 0, 2080), ('6851', 416, 0)]
        await _balance(db,c,'820','180','2080')
        with pytest.raises(DeductionExecutionError, match='not active'):
            await execute_payment(db, **c.actor, data=final)
        again = await execute_payment(db, **c.actor, data=_command(c,'SYNTHETIC-REISSUE','2080'))
        await db.commit()
        assert again.id != second.id and again.withheld_amount == 416
        await _balance(db,c,'2484','596','0')
        after = await _history(db, c)
        assert before[Result] == after[Result] and before[Event] == after[Event]
        for model in (Payment, JournalEntry, PayrollPaidIncome):
            assert before[model] and before[model] == after[model][:len(before[model])]


@pytest.mark.parametrize('state', ['partial','reversed','unpaired'])
async def test_no_enforcement_when_prior_recovery_is_open_or_inconsistent(recovery_engine, state):
    await protect(recovery_engine)
    async with AsyncSession(recovery_engine, expire_on_commit=False) as db:
        c = await _prepare(db, D(100) if state == 'partial' else PRINCIPAL)
        if state == 'reversed':
            ev = await evidence(db,c,'event_reversal',facts=dict(event_id=c.event.id, reversed_on=ON,
                original_source_sha256=c.event.source_sha256, actual_reversal_reference='SYNTHETIC reversal'))
            await reverse_recovery_event(db, company_id=c.company.id, case_id=c.case.id,
                data=RecoveryReversalCreate(evidence_id=ev.id, request_key='SYNTHETIC-UNDO'), actor_id=c.reviewer.id)
            await db.commit()
        if state == 'unpaired':
            # Exercise the interval before the companion reversal is recorded.
            # Do not commit the incomplete operation, even on a disposable DB.
            await reverse_payroll_disbursement_journal(db, company_id=c.company.id,
                payroll_disbursement_id=c.event.disbursement_id, reversal_date=ON, reversed_by=c.creator.id)
        else:
            remaining = (await recovery_position(db, company_id=c.company.id, case_id=c.case.id, as_of=DAY))[-1]
            assert remaining.principal_outstanding == (D('199.52') if state == 'partial' else PRINCIPAL)
        before = await _history(db, c)
        message = 'corresponding recovery reversal' if state == 'unpaired' else 'Outstanding PSP recovery'
        with pytest.raises((PayrollDisbursementSourceStateError, AccountingPostingError), match=message):
            await execute_payment(db, **c.actor, data=_command(c,'SYNTHETIC-BLOCKED','1000'))
        assert await _history(db, c) == before
        if state != 'unpaired':
            attempt = RecoveryCollectionCreate(income_calculation_id=c.income_id, collection_date=DAY,
                principal='100', penalty='0', authority_evidence_id=c.authority.id,
                bank_account_id=c.bank.id, request_key='SYNTHETIC-NO-SHARED-BASE')
            with pytest.raises(RecoveryError, match='Combined PSP'):
                await collect_recovery_from_salary(db, company_id=c.company.id, case_id=c.case.id,
                    data=attempt, actor_id=c.reviewer.id)
            assert await _history(db, c) == before
        await db.rollback()
