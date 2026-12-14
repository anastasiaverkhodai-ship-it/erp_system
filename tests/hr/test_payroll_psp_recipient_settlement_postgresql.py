"""One employee, separate dated sources, two orders, real bank posting and reversal."""
from datetime import datetime, timezone
from decimal import Decimal as D
import os

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.bank_statement import BankStatement
from app.models.bank_statement_line import BankStatementLine
from app.models.journal_entry import JournalEntry
from app.models.journal_entry_line import JournalEntryLine
from app.models.payroll_deduction import PayrollDeductionInstruction
from app.models.payroll_deduction_execution import PayrollWithholdingLine as Line
from app.models.payroll_deduction_legal_evidence import PayrollDeductionLegalEvidence
from app.schemas.payroll_deduction_beneficiary import DeductionBeneficiaryCreate
from app.schemas.payroll_deduction_execution import AssessmentCreate, RecipientRemittanceCreate
from app.services.accounting_posting import post_journal_entry
from app.services.accounting_reversal import AccountingReversalError
from app.services.payroll_deduction_beneficiary_service import create_beneficiary, verify_beneficiary
from app.services.payroll_deduction_execution_service import (
    DeductionExecutionError, create_assessment, execute_payment, recipient_balances,
)
from app.services.payroll_disbursement_service import reverse_payroll_disbursement_journal
from app.services.payroll_employee_balance_service import employee_payroll_balance
from app.services.payroll_recipient_remittance_service import (
    register_recipient_remittance, reverse_recipient_remittance,
)
from test_payroll_psp_combined_recovery_postgresql import (
    employee_engine, tax_engine, psp_engine, minimum_month_engine, classification_engine,
    recovery_engine, protect, _prepare, _command, _history, _legs, PRINCIPAL, START, DAY,
    Payment, Event, Result,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.getenv('RUN_POSTGRES_E2E') != '1', reason='Disposable PostgreSQL required')]


async def _second(db, c):
    now = datetime.now(timezone.utc)
    order = PayrollDeductionInstruction(
        company_id=c.company.id, employment_contract_id=c.contract.id, deduction_type='enforcement',
        method='fixed', fixed_amount=D(1000), priority=1, currency_code='UAH', effective_from=START,
        request_key='SYNTHETIC second order', created_by=c.creator.id, created_at=now)
    db.add(order)
    await db.flush()
    db.add(PayrollDeductionLegalEvidence(
        company_id=c.company.id, payroll_deduction_instruction_id=order.id,
        legal_category='enforcement_other', document_reference='SYNTHETIC order 2',
        verification_status='verified', verified_by=c.recipient.verified_by, verified_at=now,
        created_by=c.creator.id, created_at=now))
    await db.flush()
    recipient = await create_beneficiary(db, **c.actor, instruction_id=order.id, data=DeductionBeneficiaryCreate(
        request_key='recipient-2', recipient_name='Synthetic recipient 2', recipient_identifier='TEST-2',
        iban='UA350000000000000000000000002', settlement_kind='recipient_payment',
        account_id=c.recipient.account_id, document_reference='SYNTHETIC bank details 2', valid_from=START))
    await verify_beneficiary(db, company_id=c.company.id, beneficiary_id=recipient.id, actor_id=c.recipient.verified_by)
    return AssessmentCreate(instruction_id=order.id, beneficiary_id=recipient.id,
        rule_approval_id=c.assessment.rule_approval_id, reference='SYNTHETIC second claim',
        request_key='assessment-2', amount=D(1000), priority=1, priority_reference='SYNTHETIC equal rank',
        individual_limit_percentage=D(20), effective_from=START)


async def _transfer(db, c):
    journal = JournalEntry(company_id=c.company.id, entry_date=DAY, description='SYNTHETIC transfer',
                           status='draft', created_by=c.creator.id)
    journal.lines = [
        JournalEntryLine(line_no=1, account_id=c.recipient.account_id, debit=D(125), credit=D(0)),
        JournalEntryLine(line_no=2, account_id=c.bank.accounting_account_id, debit=D(0), credit=D(125))]
    db.add(journal)
    await db.flush()
    await post_journal_entry(db, c.company.id, journal.id)
    statement = BankStatement(company_id=c.company.id, bank_account_id=c.bank.id, external_id='two-orders')
    db.add(statement)
    await db.flush()
    receipt = BankStatementLine(company_id=c.company.id, bank_statement_id=statement.id, bank_account_id=c.bank.id,
        external_line_id='SYNTHETIC partial', transaction_date=DAY, amount=D(-125), currency_code='UAH',
        counterparty_account=c.recipient.iban)
    db.add(receipt)
    await db.flush()
    assert await _legs(db, journal.id) == [('311', 0, 125), ('6851', 125, 0)]
    return dict(beneficiary_id=c.recipient.id, journal_entry_id=journal.id, bank_statement_line_id=receipt.id,
                request_key='recipient-transfer-125')


async def _balances(db, c):
    result = await recipient_balances(db, company_id=c.company.id, as_of=DAY)
    return {r['beneficiary_id']: r['balance'] for r in result['recipients']}


async def test_two_orders_after_recovery_partial_remittance_and_reversal(recovery_engine):
    await protect(recovery_engine)
    async with AsyncSession(recovery_engine, expire_on_commit=False) as db:
        c = await _prepare(db, PRINCIPAL)
        command = _command(c, 'SYNTHETIC separate enforcement', '1000', '100')
        data = await _second(db, c)
        before = await _history(db, c)
        with pytest.raises(DeductionExecutionError, match='Every effective instruction'):
            await execute_payment(db, **c.actor, data=command)
        assert before == await _history(db, c)
        second = await create_assessment(db, **c.actor, data=data)
        batch = await execute_payment(db, **c.actor, data=command)
        await db.commit()
        assert batch.protected_amount == 100 and batch.withheld_amount == 360
        assert (await db.get(Payment, batch.disbursement_id)).amount == 640
        rows = (await db.scalars(select(Line).where(Line.batch_id == batch.id))).all()
        assert {line.assessment_id: line.amount for line in rows} == {c.assessment.id: 180, second.id: 180}
        ids = {line.assessment_id: line.id for line in rows}
        transfer = await _transfer(db, c)
        def request(order):
            return RecipientRemittanceCreate(**transfer, allocations=[
                dict(withholding_line_id=ids[order.id], amount=125)])
        with pytest.raises(DeductionExecutionError, match='prior withholding for this recipient'):
            await register_recipient_remittance(db, **c.actor, data=request(second))
        remit = await register_recipient_remittance(db, **c.actor, data=request(c.assessment))
        await db.commit()
        assert (await register_recipient_remittance(db, **c.actor, data=request(c.assessment))).id == remit.id
        assert await _balances(db, c) == {c.recipient.id: 55, second.beneficiary_id: 180}
        reverse = dict(company_id=c.company.id, payroll_disbursement_id=batch.disbursement_id,
                       reversal_date=DAY, reversed_by=c.creator.id)
        with pytest.raises(AccountingReversalError, match='recipient remittances'):
            await reverse_payroll_disbursement_journal(db, **reverse)
        await reverse_recipient_remittance(db, **c.actor, remittance_id=remit.id, reversal_date=DAY)
        await db.commit()
        history = await _history(db, c)
        with pytest.raises(DeductionExecutionError, match='remittance is not active'):
            await register_recipient_remittance(db, **c.actor, data=request(c.assessment))
        assert await _history(db, c) == history
        assert await _balances(db, c) == {c.recipient.id: 180, second.beneficiary_id: 180}
        undo = await reverse_payroll_disbursement_journal(db, **reverse)
        assert await _legs(db, undo.id) == [('311', 640, 0), ('66', 0, 1000), ('6851', 360, 0)]
        assert await _balances(db, c) == {}
        reissue = await execute_payment(db, **c.actor, data=_command(c, 'SYNTHETIC reissue', '3080', '100'))
        assert reissue.withheld_amount == 1192
        await db.commit()
    async with AsyncSession(recovery_engine, expire_on_commit=False) as db:
        row, = (await employee_payroll_balance(db, company_id=c.company.id,
            employee_id=c.employee.id, as_of=DAY))['balances']
        assert row['paid_net'] == 3080 + 1888 and row['deducted_amount'] == PRINCIPAL + 1192
        assert row['balance'] == 0
        assert await _balances(db, c) == {c.recipient.id: 596, second.beneficiary_id: 596}
        after = await _history(db, c)
        assert after[Event] == before[Event] and after[Result] == before[Result]
