"""Synthetic September 2026 cases. Priority and ceilings are documented inputs."""
import os
from datetime import date, datetime, timezone
from decimal import Decimal as D

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.accounting_period import AccountingPeriod
from app.models.bank_account import BankAccount
from app.models.bank_statement import BankStatement
from app.models.bank_statement_line import BankStatementLine
from app.models.employee import Employee
from app.models.journal_entry import JournalEntry
from app.models.journal_entry_line import JournalEntryLine
from app.models.payroll_deduction import PayrollDeductionInstruction
from app.models.payroll_deduction_execution import (
    PayrollWithholdingBatch as Batch, PayrollWithholdingLine as Line,
)
from app.models.payroll_deduction_legal_evidence import PayrollDeductionLegalEvidence
from app.models.payroll_disbursement import PayrollDisbursement
from app.schemas.payroll_deduction_beneficiary import DeductionBeneficiaryCreate
from app.schemas.payroll_deduction_execution import AssessmentCreate, RecipientRemittanceCreate
from app.services.accounting_posting import post_journal_entry
from app.services.accounting_reversal import AccountingReversalError
from app.services.payroll_accounting_service import generate_and_post_payroll_journal_entry
from app.services.payroll_deduction_beneficiary_service import create_beneficiary, verify_beneficiary
from app.services.payroll_deduction_execution_service import (
    DeductionExecutionError, assessment_used, create_assessment, execute_payment, recipient_balances,
)
from app.services.payroll_disbursement_service import (
    PayrollDisbursementSourceStateError, reverse_payroll_disbursement_journal,
)
from app.services.payroll_employee_balance_service import employee_payroll_balance
from app.services.payroll_recipient_remittance_service import (
    register_recipient_remittance, reverse_recipient_remittance,
)
from app.services.payroll_tax_balance_service import payroll_tax_balances
from app.services.payroll_tax_remittance_service import register_tax_remittance
from test_employee_foundation import employee_engine
from test_payroll_deduction_execution_postgresql import authorize, protect, request, seed
from test_payroll_severance_snapshot_service_postgresql import _run_severance_snapshot_service_e2e
from test_payroll_tax_remittance import payment as tax_payment, request as tax_request

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(os.getenv('RUN_POSTGRES_E2E') != '1', reason='Isolated PostgreSQL only'),
]

START = date(2026, 9, 1)
END = date(2026, 9, 30)
TAXES = {
    'personal_income_tax': D('2347.20'), 'military_levy': D('652'),
    'unified_social_contribution': D('228.80'),
}


async def _additional_order(db, company, user, contract, first, claim, number):
    # Same approved category and documented rank. Distinct instruments and amounts due.
    now = datetime.now(timezone.utc)
    order = PayrollDeductionInstruction(
        company_id=company.id, employment_contract_id=contract.id, deduction_type='enforcement',
        method='fixed', fixed_amount=D(1000), priority=1, currency_code='UAH', effective_from=START,
        request_key=f'order-{number}', created_by=user.id, created_at=now,
    )
    db.add(order)
    await db.flush()
    db.add(PayrollDeductionLegalEvidence(
        company_id=company.id, payroll_deduction_instruction_id=order.id,
        legal_category='enforcement_other', document_reference=f'SYNTHETIC order {number}',
        verification_status='verified', verified_by=first.verified_by, verified_at=now,
        created_by=user.id, created_at=now,
    ))
    await db.flush()
    recipient = await create_beneficiary(
        db, company_id=company.id, instruction_id=order.id, actor_id=user.id,
        data=DeductionBeneficiaryCreate(
            request_key=f'recipient-{number}', recipient_name=f'Test executor {number}',
            recipient_identifier=f'TEST-{number}', iban={2: 'UA350000000000000000000000002', 3: 'UA080000000000000000000000003'}[number],
            settlement_kind='recipient_payment', account_id=first.account_id,
            document_reference=f'SYNTHETIC bank details {number}', valid_from=START,
        ),
    )
    await verify_beneficiary(db, company_id=company.id, beneficiary_id=recipient.id, actor_id=first.verified_by)
    return AssessmentCreate(
        instruction_id=order.id, beneficiary_id=recipient.id, rule_approval_id=claim.rule_approval_id,
        reference=f'SYNTHETIC new amount {number}', request_key=f'assessment-{number}',
        amount=D(1000), priority=1, priority_reference=f'SYNTHETIC confirmed equal rank {number}',
        individual_limit_percentage=D(20), effective_from=START,
    )


async def _finance(db, company, user, employee, contract, calc):
    db.add(AccountingPeriod(
        company_id=company.id, year=2026, month=9, start_date=START, end_date=END,
        status='open', is_locked=False,
    ))
    accounts = {}
    for code, kind in [('92', 'expense'), ('94', 'expense'), ('378', 'asset'), ('311', 'asset'),
                       ('66', 'liability'), ('64', 'liability'), ('65', 'liability')]:
        account = Account(
            company_id=company.id, code=code, name=f'Payroll {code}', account_type=kind,
            normal_balance='credit' if kind == 'liability' else 'debit',
            is_postable=True, is_system=True, is_active=True,
        )
        db.add(account)
        await db.flush()
        accounts[code] = account.id
    bank = BankAccount(
        company_id=company.id, name='Payroll bank', account_number='settlement-bank',
        currency_code='UAH', accounting_account_id=accounts['311'], is_active=True,
    )
    db.add(bank)
    worker = await db.get(Employee, employee.id)
    worker.payment_iban = 'UA620000000000000000000000001'
    await db.flush()
    journal = await generate_and_post_payroll_journal_entry(
        db, company_id=company.id, payroll_calculation_id=calc.id, created_by=user.id,
    )
    assert journal.entry_date == contract.end_date
    assert sum(x.debit for x in journal.lines) == sum(x.credit for x in journal.lines) == D('13268.80')
    for component, amount in TAXES.items():
        source = await tax_payment(db, company, user, accounts, bank, amount, component, day=contract.end_date)
        data = tax_request(source, bank, calc, amount, component, component)
        await register_tax_remittance(db, company_id=company.id, data=data, created_by=user.id)
    return accounts, bank


async def _counts(db, company_id):
    return [await db.scalar(select(func.count(model.id)).where(model.company_id == company_id))
            for model in (PayrollDisbursement, Batch, Line, JournalEntry)]


async def _posted(db, company_id, batch):
    return (await db.scalars(select(JournalEntry).where(
        JournalEntry.company_id == company_id, JournalEntry.payroll_disbursement_id == batch.disbursement_id,
        JournalEntry.status == 'posted', JournalEntry.reversal_of_id.is_(None),
    ))).one()


async def _lines(db, journal):
    rows = (await db.scalars(select(JournalEntryLine).where(
        JournalEntryLine.journal_entry_id == journal.id,
    ))).all()
    return sorted((line.account_id, line.debit, line.credit) for line in rows)


async def _mixed_settlement(db, company, user, employee, contract, calc, tax):
    day = contract.end_date
    assert day == date(2026, 9, 15) and tax.net_amount == D('10040.80')
    accounts, bank = await _finance(db, company, user, employee, contract, calc)
    first, claim = await authorize(db, company, user, contract, D(1000), migrated=True)
    actor = dict(company_id=company.id, actor_id=user.id)
    orders = [claim]
    for number in (2, 3):
        data = await _additional_order(db, company, user, contract, first, claim, number)
        if number == 3:
            before = await _counts(db, company.id)
            with pytest.raises(DeductionExecutionError, match='Every effective instruction'):
                await execute_payment(db, **actor, data=request(calc, bank, 'missing', amount=tax.net_amount)
                                      .model_copy(update={'payment_date': day}))
            assert await _counts(db, company.id) == before
        orders.append(await create_assessment(db, **actor, data=data))

    async def check(as_of, paid, deducted, outstanding):
        balance = await employee_payroll_balance(db, company_id=company.id, employee_id=employee.id, as_of=as_of)
        assert balance['complete'] and len(balance['balances']) == 1
        row = balance['balances'][0]
        assert row['accrued_net'] == D('10040.80')
        assert (row['paid_net'], row['deducted_amount'], row['balance']) == (paid, deducted, outstanding)
        recipients = (await recipient_balances(db, company_id=company.id, as_of=as_of))['recipients']
        assert sum(r['balance'] for r in recipients) == deducted
        for r in recipients:
            assert r['withheld_amount'] == r['balance'] and r['remitted_amount'] == 0
        taxes = await payroll_tax_balances(db, company_id=company.id, as_of=as_of)
        assert {r['component']: (r['accrued_amount'], r['paid_amount'], r['outstanding_amount'])
                for r in taxes['totals']} == {key: (value, value, 0) for key, value in TAXES.items()}

    # Gross severance 12000 less PIT 2160 and levy 600 leaves 9240 protected.
    partial = request(calc, bank, 'protected-part', amount=D(9000)).model_copy(update={'payment_date': day})
    part = await execute_payment(db, **actor, data=partial)
    assert (part.protected_amount, part.withheld_amount) == (9000, 0)
    await check(day, 9000, 0, D('1040.80'))
    final = request(calc, bank, 'protected-rest', amount=D('1040.80')).model_copy(update={'payment_date': day})
    batch = await execute_payment(db, **actor, data=final)
    assert (batch.protected_amount, batch.withheld_amount) == (240, D('400.40'))
    rows = (await db.scalars(select(Line).where(Line.batch_id == batch.id).order_by(Line.assessment_id))).all()
    assert [r.assessment_id for r in rows] == [order.id for order in orders]
    assert [r.amount for r in rows] == [D('133.47'), D('133.47'), D('133.46')]
    assert all(r.requested_amount == 1000 and r.amount <= D('160.16') for r in rows)
    payout = await db.get(PayrollDisbursement, batch.disbursement_id)
    assert payout.amount == D('640.40') and payout.withheld_amount == D('400.40')
    journal = await _posted(db, company.id, batch)
    expected = sorted([(accounts['66'], D('1040.80'), 0), (accounts['311'], 0, D('640.40')),
                       (first.account_id, 0, D('400.40'))])
    assert await _lines(db, journal) == expected
    await check(day, D('9640.40'), D('400.40'), 0)
    before = await _counts(db, company.id)
    assert (await execute_payment(db, **actor, data=final)).id == batch.id
    with pytest.raises(DeductionExecutionError, match='different data'):
        await execute_payment(db, **actor, data=final.model_copy(update={'protected_amount': D(1)}))
    with pytest.raises(PayrollDisbursementSourceStateError, match='remaining'):
        await execute_payment(db, **actor, data=final.model_copy(update={'request_key': 'extra', 'amount': D('0.01')}))
    reversal_day = date(2026, 9, 16)
    reverse = dict(company_id=company.id, reversal_date=reversal_day, reversed_by=user.id)
    with pytest.raises(AccountingReversalError, match='later severance payments'):
        await reverse_payroll_disbursement_journal(db, **reverse, payroll_disbursement_id=part.disbursement_id)
    assert await _counts(db, company.id) == before
    reversal = await reverse_payroll_disbursement_journal(db, **reverse, payroll_disbursement_id=batch.disbursement_id)
    assert reversal.reversal_of_id == journal.id
    assert await _lines(db, reversal) == sorted((account, credit, debit) for account, debit, credit in expected)
    await check(day, D('9640.40'), D('400.40'), 0)
    await check(reversal_day, 9000, 0, D('1040.80'))
    with pytest.raises(DeductionExecutionError, match='not active'):
        await execute_payment(db, **actor, data=final)
    reissue = final.model_copy(update={'payment_date': reversal_day, 'request_key': 'corrected-rest'})
    replacement = await execute_payment(db, **actor, data=reissue)
    assert replacement.id != batch.id and replacement.protected_amount == 240
    assert await _lines(db, await _posted(db, company.id, replacement)) == expected
    await check(END, D('9640.40'), D('400.40'), 0)
    for row in rows:
        assert await assessment_used(db, company.id, row.assessment_id, END) == row.amount
    assert (await _counts(db, company.id))[:3] == [3, 3, 9]


async def test_severance_three_confirmed_orders_protected_remainder_reversal_and_reissue():
    await _run_severance_snapshot_service_e2e(
        exercise_financial_path=True, trusted_policy=True, financial_callback=_mixed_settlement, termination_day=15,
    )


async def test_two_orders_salary_bank_remittance_correction_and_reversal(employee_engine):
    from app.schemas.payroll_deduction_execution import AssessmentCorrectionCreate
    from app.services.payroll_deduction_execution_service import correct_assessment

    await protect(employee_engine)
    async with AsyncSession(employee_engine, expire_on_commit=False) as db:
        company, user, contract, calc, insurance_bank, first, claim = await seed(db)
        actor = dict(company_id=company.id, actor_id=user.id)
        # Ordinary salary component only. No insurance receipt or special-account transfer.
        gl = Account(company_id=company.id, code='311', name='Ordinary salary bank', account_type='asset',
                     normal_balance='debit', is_postable=True, is_system=True, is_active=True)
        db.add(gl)
        await db.flush()
        bank = BankAccount(company_id=company.id, name='Ordinary salary', account_number='ordinary-salary',
                           currency_code='UAH', accounting_account_id=gl.id, is_active=True)
        db.add(bank)
        await db.flush()
        assert bank.id != insurance_bank.id and gl.id != insurance_bank.accounting_account_id
        other = await _additional_order(db, company, user, contract, first, claim, 2)
        second = await create_assessment(db, **actor, data=other)
        original = request(calc, bank, 'two-orders', amount=D(1000)).model_copy(update={
            'income_reference': 'SYNTHETIC ordinary salary 1000 from wage 3100 gross, no insurance funds',
        })
        batch = await execute_payment(db, **actor, data=original)
        assert batch.withheld_amount == 400
        assert (await db.get(PayrollDisbursement, batch.disbursement_id)).amount == 600
        rows = (await db.scalars(select(Line).where(Line.batch_id == batch.id))).all()
        assert {line.assessment_id: line.amount for line in rows} == {claim.id: 200, second.id: 200}
        ids = {line.assessment_id: line.id for line in rows}
        source = await _posted(db, company.id, batch)
        assert (gl.id, 0, 600) in await _lines(db, source)

        async def open_amounts(as_of):
            result = await recipient_balances(db, company_id=company.id, as_of=as_of)
            return {r['beneficiary_id']: r['balance'] for r in result['recipients']}

        assert await open_amounts(END) == {first.id: 200, second.beneficiary_id: 200}
        payment = JournalEntry(company_id=company.id, entry_date=END, description='SYNTHETIC partial transfer',
                               status='draft', created_by=user.id)
        payment.lines = [
            JournalEntryLine(line_no=1, account_id=first.account_id, debit=D(125), credit=D(0)),
            JournalEntryLine(line_no=2, account_id=gl.id, debit=D(0), credit=D(125)),
        ]
        db.add(payment)
        await db.flush()
        await post_journal_entry(db, company.id, payment.id)
        statement = BankStatement(company_id=company.id, bank_account_id=bank.id, external_id='two-orders')
        db.add(statement)
        await db.flush()
        evidence = BankStatementLine(
            company_id=company.id, bank_statement_id=statement.id, bank_account_id=bank.id,
            external_line_id='two-orders-transfer', transaction_date=END, amount=D(-125),
            currency_code='UAH', counterparty_account=first.iban,
        )
        db.add(evidence)
        await db.flush()

        def remittance(order):
            return RecipientRemittanceCreate(
                beneficiary_id=first.id, journal_entry_id=payment.id, bank_statement_line_id=evidence.id,
                request_key='recipient-125', allocations=[dict(withholding_line_id=ids[order.id], amount=125)],
            )

        before = await _counts(db, company.id)
        # Identical GL account and withholding value do not authorize cross-recipient allocation.
        with pytest.raises(DeductionExecutionError, match='prior withholding for this recipient'):
            await register_recipient_remittance(db, **actor, data=remittance(second))
        remit = await register_recipient_remittance(db, **actor, data=remittance(claim))
        assert (await register_recipient_remittance(db, **actor, data=remittance(claim))).id == remit.id
        with pytest.raises(DeductionExecutionError, match='already attributed'):
            await register_recipient_remittance(
                db, **actor, data=remittance(claim).model_copy(update={'request_key': 'same-statement'}),
            )
        reverse = dict(company_id=company.id, payroll_disbursement_id=batch.disbursement_id,
                       reversal_date=END, reversed_by=user.id)
        with pytest.raises(AccountingReversalError, match='recipient remittances'):
            await reverse_payroll_disbursement_journal(db, **reverse)
        assert await _counts(db, company.id) == before
        assert await open_amounts(END) == {first.id: 75, second.beneficiary_id: 200}
        await reverse_recipient_remittance(db, **actor, remittance_id=remit.id, reversal_date=END)
        assert await open_amounts(END) == {first.id: 200, second.beneficiary_id: 200}
        reversal = await reverse_payroll_disbursement_journal(db, **reverse)
        assert reversal.reversal_of_id == source.id
        assert await open_amounts(END) == {}
        assert await assessment_used(db, company.id, claim.id, END) == 0
        assert await assessment_used(db, company.id, second.id, END) == 0

        # A new confirmed amount supersedes only order 2, starting the next day.
        tomorrow = date(2026, 10, 1)
        db.add(AccountingPeriod(company_id=company.id, year=2026, month=10, start_date=tomorrow,
                                end_date=date(2026, 10, 31), status='open', is_locked=False))
        await db.flush()
        correction = AssessmentCorrectionCreate(
            request_key='new-order-2', effective_from=tomorrow, reason='SYNTHETIC confirmed new remainder',
            replacement=other.model_copy(update={'request_key': 'order-2-replacement', 'amount': D(35),
                                                 'reference': 'SYNTHETIC corrected remainder', 'effective_from': tomorrow}),
        )
        with pytest.raises(DeductionExecutionError, match='follow the last recorded payment'):
            await correct_assessment(db, **actor, assessment_id=second.id, data=AssessmentCorrectionCreate(
                request_key='too-early', effective_from=END, reason='SYNTHETIC missing effective date boundary',
            ))
        closed = await correct_assessment(db, **actor, assessment_id=second.id, data=correction)
        assert (await correct_assessment(db, **actor, assessment_id=second.id, data=correction)).id == closed.id
        with pytest.raises(DeductionExecutionError, match='backdate'):
            await execute_payment(db, **actor, data=original.model_copy(update={'request_key': 'backdate'}))
        new_payment = original.model_copy(update={'payment_date': tomorrow, 'request_key': 'reissue'})
        new_batch = await execute_payment(db, **actor, data=new_payment)
        assert new_batch.withheld_amount == 235
        assert (await db.get(PayrollDisbursement, new_batch.disbursement_id)).amount == 765
        assert await open_amounts(END) == {}
        assert await open_amounts(tomorrow) == {first.id: 200, second.beneficiary_id: 35}
        await db.commit()
        db.expire_all()
        # Explicit SQL reload after commit checks both original and corrected posting histories.
        persisted = (await db.execute(select(Batch.request_key, Line.assessment_id, Line.amount)
                     .join(Line, Line.batch_id == Batch.id).where(Batch.request_key.in_(['two-orders', 'reissue']))
                     .order_by(Batch.id, Line.assessment_id))).all()
        assert [x.amount for x in persisted] == [200, 200, 200, 35]
        assert persisted[0].assessment_id == persisted[2].assessment_id
        assert persisted[1].assessment_id != persisted[3].assessment_id


async def test_actual_insurance_account_cannot_back_salary_deduction_or_recipient_transfer(employee_engine):
    from test_payroll_insurance_funding import receipt, request as funding_request, register_insurance_funding
    from app.models.payroll_deduction_execution import PayrollRecipientRemittance

    await protect(employee_engine)
    async with AsyncSession(employee_engine, expire_on_commit=False) as db:
        company, user, contract, calc, insurance, first, claim = await seed(db)
        actor = dict(company_id=company.id, actor_id=user.id)
        account = await db.scalar(select(Account.id).where(Account.company_id == company.id, Account.code == '378'))
        credit = await receipt(db, company, user, {'378': account}, insurance, D(300))
        await register_insurance_funding(db, company_id=company.id, created_by=user.id,
            data=funding_request(credit, insurance, calc, D(300), 'actual-funding-proof'))
        baseline = await _counts(db, company.id)
        with pytest.raises(DeductionExecutionError, match='Insurance special account'):
            await execute_payment(db, **actor, data=request(calc, insurance, 'restricted-salary'))
        assert await _counts(db, company.id) == baseline

        gl = Account(company_id=company.id, code='311', name='Ordinary salary bank', account_type='asset',
                     normal_balance='debit', is_postable=True, is_system=True, is_active=True)
        db.add(gl)
        await db.flush()
        bank = BankAccount(company_id=company.id, name='Ordinary salary', account_number='ordinary-salary',
                           currency_code='UAH', accounting_account_id=gl.id, is_active=True)
        db.add(bank)
        await db.flush()
        batch = await execute_payment(db, **actor, data=request(calc, bank, 'ordinary-salary'))
        line = (await db.scalars(select(Line).where(Line.batch_id == batch.id))).one()
        assert line.amount == batch.withheld_amount == 200
        payment = JournalEntry(company_id=company.id, entry_date=END, description='SYNTHETIC wrong source',
                               status='draft', created_by=user.id)
        payment.lines = [
            JournalEntryLine(line_no=1, account_id=first.account_id, debit=D(125), credit=D(0)),
            JournalEntryLine(line_no=2, account_id=insurance.accounting_account_id, debit=D(0), credit=D(125)),
        ]
        db.add(payment)
        await db.flush()
        await post_journal_entry(db, company.id, payment.id)
        statement = BankStatement(company_id=company.id, bank_account_id=insurance.id, external_id='restricted')
        db.add(statement)
        await db.flush()
        evidence = BankStatementLine(
            company_id=company.id, bank_statement_id=statement.id, bank_account_id=insurance.id,
            external_line_id='invalid-transfer', transaction_date=END, amount=D(-125),
            currency_code='UAH', counterparty_account=first.iban,
        )
        db.add(evidence)
        await db.flush()
        request_data = RecipientRemittanceCreate(
            beneficiary_id=first.id, journal_entry_id=payment.id, bank_statement_line_id=evidence.id,
            request_key='restricted-125', allocations=[dict(withholding_line_id=line.id, amount=125)])
        before = await _counts(db, company.id)
        with pytest.raises(DeductionExecutionError, match='Insurance special account'):
            await register_recipient_remittance(db, **actor, data=request_data)
        assert not await db.scalar(select(PayrollRecipientRemittance.id).where(
            PayrollRecipientRemittance.company_id == company.id))
        assert await _counts(db, company.id) == before
        balances = await recipient_balances(db, company_id=company.id, as_of=END)
        assert [(r['beneficiary_id'], r['balance']) for r in balances['recipients']] == [(first.id, D(200))]
        await db.rollback()
