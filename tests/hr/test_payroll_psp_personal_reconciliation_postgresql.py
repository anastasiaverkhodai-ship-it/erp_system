"""Synthetic documents and genuine native postings in disposable PostgreSQL only."""
from datetime import date
from decimal import Decimal as D
import os

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.journal_entry import JournalEntry
from app.models.payroll_disbursement import PayrollDisbursement
from app.models.payroll_paid_income import PayrollPaidIncome
from app.models.payroll_psp_recovery import PayrollPSPRecoveryEvent as Event
from app.models.payroll_tax_remittance import PayrollTaxRemittance as Remittance
from app.schemas.payroll_psp_recovery import RecoveryReversalCreate, RestorationCreate
from app.services.payroll_employee_balance_service import employee_payroll_balance
from app.services.payroll_psp_personal_reconciliation import reconcile_personal_repayment
from app.services.payroll_psp_recovery_plan import RecoveryError
from app.services.payroll_psp_recovery_reversal import reverse_recovery_event
from app.services.payroll_psp_recovery_service import recovery_position
from app.services.payroll_psp_restoration_service import create_restoration_proof
from app.services.payroll_tax_policy_correction_source import snapshot_row, source_hash
from app.services.payroll_tax_remittance_service import register_tax_remittance, reverse_tax_remittance
from test_payroll_psp_annual_disclosure_postgresql import (
    employee_engine, tax_engine, psp_engine, classification_engine, minimum_month_engine,
    recovery_engine, batch_engine, advance_engine, annual_engine,
    JAN, declaration, evidence, submit, seed_final, seed_recovery,
)
from test_payroll_psp_recovery_postgresql import collect, ON
from test_payroll_tax_remittance import payment, request

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.getenv('RUN_POSTGRES_E2E') != '1', reason='Disposable PostgreSQL required')]
NEXT = date(2027, 1, 23)
LATER = date(2027, 1, 26)
REF = 'SYNTHETIC accepted employee declaration'
BANK = 'SYNTHETIC employer payment 6001'


async def receipt(db, c, principal, penalty='0', *, ref='SYNTHETIC personal 12001',
                  paid=JAN, received=None, declaration_ref=REF):
    return await evidence(db, c, 'personal_repayment', issued=paid, received=received or paid, facts=dict(
        case_id=c.case.id, principal=principal, penalty=penalty, paid_on=paid,
        accepted_annual_declaration_reference=declaration_ref, actual_budget_payment_reference=ref))


async def snapshot(db, company_id):
    return {model.__tablename__: [snapshot_row(row) for row in (await db.scalars(
        select(model).where(model.company_id == company_id).order_by(model.id)
        .execution_options(populate_existing=True))).all()]
        for model in (Event, JournalEntry, PayrollDisbursement, PayrollPaidIncome, Remittance)}


async def view(db, c, as_of=JAN):
    return await reconcile_personal_repayment(db, company_id=c.company.id, case_id=c.case.id, as_of=as_of)


async def remit(db, c, amount):
    liability = await db.scalar(select(Account.id).where(Account.company_id == c.company.id, Account.code == '64'))
    journal = await payment(db, c.company, c.creator, {'64': liability}, c.bank, D(amount), day=ON)
    data = request(journal, c.bank, c.replacement, D(amount), 'SYNTHETIC EMPLOYER TAX').model_copy(
        update={'document_reference': 'SYNTHETIC employer transfer document', 'budget_payment_reference': BANK})
    row = await register_tax_remittance(db, company_id=c.company.id, data=data, created_by=c.creator.id)
    await db.commit()
    assert (await db.get(JournalEntry, row.journal_entry_id)).status == 'posted'
    return row


async def test_two_period_final_receipts_and_declaration_reversal_preserve_history(annual_engine):
    async with AsyncSession(annual_engine, expire_on_commit=False) as db:
        c = await seed_final(db)
        with pytest.raises(RecoveryError, match='active annual'):
            await view(db, c)
        event = await submit(db, c, await declaration(db, c))
        await db.commit()
        before = await snapshot(db, c.company.id)
        assert len(before[PayrollPaidIncome.__tablename__]) == 2
        with pytest.raises(RecoveryError, match='No independently'):
            await view(db, c)
        first = await receipt(db, c, '100')
        second = await receipt(db, c, '217.52', paid=date(2027, 1, 22), received=NEXT,
                               ref='SYNTHETIC personal 12002')
        await db.commit()
        partial = await view(db, c, date(2027, 1, 22))
        assert partial['principal_attribution'] == 'PER_REVISION_ALLOCATION_REQUIRED'
        assert partial['undocumented_remainder'] == {'principal': '217.52', 'penalty': '0'}
        assert [x['evidence_id'] for x in partial['receipts']] == [first.id]
        assert all('documented_personal_principal' not in x for x in partial['pit_sources'])
        full = await view(db, c, NEXT)
        assert full['annual_event_id'] == event.id and full['tax_year'] == 2026
        assert full['branch'] == 'pcu_169_4_4' and full['principal_attribution'] == 'EXACT_PRINCIPAL'
        assert sorted(D(x['documented_personal_principal']) for x in full['pit_sources']) == [D(18), D('299.52')]
        assert full['ledger_outstanding'] == full['personal_receipts'] == dict(principal='317.52', penalty='0')
        assert full['undocumented_remainder'] == dict(principal='0', penalty='0')
        assert full['financial_application'] == 'BLOCKED' and not full['employer_bank_posting']
        assert not full['restores_psp'] and 'SYNTHETIC' not in str(full)
        assert [x['evidence_id'] for x in full['receipts']] == [first.id, second.id]
        assert source_hash({k: v for k, v in full.items() if k != 'reconciliation_sha256'}) == full['reconciliation_sha256']
        with pytest.raises(RecoveryError, match='allocation'):
            await submit(db, c, first, key='SYNTHETIC payment application blocked')
        assert await snapshot(db, c.company.id) == before
        await db.commit()
    async with AsyncSession(annual_engine, expire_on_commit=False) as db:
        assert await view(db, c, NEXT) == full
        cancellation = await evidence(db, c, 'event_reversal', issued=LATER, received=LATER, facts=dict(
            event_id=event.id, reversed_on=LATER, original_source_sha256=event.source_sha256,
            actual_reversal_reference='SYNTHETIC correction of declaration'))
        await reverse_recovery_event(db, company_id=c.company.id, case_id=c.case.id, actor_id=c.reviewer.id,
            data=RecoveryReversalCreate(evidence_id=cancellation.id, request_key='SYNTHETIC reversal'))
        await db.commit()
        with pytest.raises(RecoveryError, match='active annual'):
            await view(db, c, LATER)
        assert await view(db, c, NEXT) == full
        after = await snapshot(db, c.company.id)
        assert after.pop(Event.__tablename__)[0:1] == before.pop(Event.__tablename__)
        assert after == before


async def test_partial_salary_collection_and_personal_receipts_do_not_double_book(annual_engine):
    async with AsyncSession(annual_engine, expire_on_commit=False) as db:
        c = await seed_recovery(db, violation=True)
        event = await collect(db, c, '100', '40')
        await db.commit()
        assert (await db.get(PayrollDisbursement, event.disbursement_id)).amount == D('3239.52')
        await remit(db, c, '520.48')
        statement = await evidence(db, c, 'annual_declaration', issued=JAN, received=JAN, facts=dict(
            case_id=c.case.id, tax_year=2026, principal='199.52', penalty='259.52', declaration_reference=REF,
            statement_received_on=JAN, termination_contract_id=None))
        await submit(db, c, statement)
        await receipt(db, c, '0', '50')
        await receipt(db, c, '199.52', '209.52', ref='SYNTHETIC personal 12003', paid=NEXT)
        await db.commit()
        before = await snapshot(db, c.company.id)
        partial = await view(db, c)
        assert partial['principal_attribution'] == 'PENALTY_ONLY'
        assert partial['undocumented_remainder'] == dict(principal='199.52', penalty='209.52')
        full = await view(db, c, NEXT)
        assert full['principal_attribution'] == 'EXACT_PRINCIPAL'
        assert full['ledger_outstanding'] == full['personal_receipts'] == dict(principal='199.52', penalty='259.52')
        assert full['undocumented_remainder'] == dict(principal='0', penalty='0')
        assert [x['debit_minus_credit'] for x in full['employee_receivable_journals']] == ['599.04', '-140']
        source, = full['pit_sources']
        assert source['corrected_pit'] == '720' and source['employer_pit_peak'] == source['employer_pit_as_of'] == '520.48'
        assert source['employer_ledger_outstanding'] == source['documented_personal_principal'] == '199.52'
        balance = await employee_payroll_balance(db, company_id=c.company.id, employee_id=c.employee.id, as_of=NEXT)
        assert balance['complete'] and balance['balances'][0]['balance'] == 0
        with pytest.raises(RecoveryError, match='actual full payment'):
            await create_restoration_proof(db, company_id=c.company.id, case_id=c.case.id, actor_id=c.reviewer.id,
                data=RestorationCreate(employer_coverage_evidence_id=c.coverage.id, as_of=NEXT,
                                       request_key='SYNTHETIC no auto restoration'))
        state = (await recovery_position(db, company_id=c.company.id, case_id=c.case.id, as_of=NEXT))[-1]
        assert state.fully_repaid_on is None and state.principal_outstanding == D('199.52')
        assert await snapshot(db, c.company.id) == before


async def test_company_bank_payment_reversal_and_no_reuse_of_its_reference(annual_engine):
    async with AsyncSession(annual_engine, expire_on_commit=False) as db:
        c = await seed_recovery(db, violation=True)
        company_payment = await remit(db, c, '420.49')
        await submit(db, c, await declaration(db, c))
        await receipt(db, c, '299.52', '299.52')
        await db.commit()
        with pytest.raises(RecoveryError, match='overlaps employer'):
            await view(db, c)
        await reverse_tax_remittance(db, company_id=c.company.id, remittance_id=company_payment.id,
                                     reversal_date=ON, reversed_by=c.creator.id)
        await db.commit()
        report = await view(db, c)
        assert report['pit_sources'][0]['employer_pit_peak'] == '0'
        assert report['personal_receipts'] == dict(principal='299.52', penalty='299.52')
        with pytest.raises(RecoveryError, match='company remittance'):
            async with db.begin_nested():
                await receipt(db, c, '1', ref=BANK.lower())
                await view(db, c)
        assert await view(db, c) == report


async def test_missing_ambiguous_or_excess_receipts_leave_financial_state_intact(annual_engine):
    async with AsyncSession(annual_engine, expire_on_commit=False) as db:
        c = await seed_recovery(db, violation=True)
        await submit(db, c, await declaration(db, c))
        first = await receipt(db, c, '100', '10')
        await db.commit()
        original = await view(db, c)
        before = await snapshot(db, c.company.id)
        with pytest.raises(RecoveryError, match='Company not found'):
            await reconcile_personal_repayment(db, company_id=2147483647, case_id=c.case.id, as_of=JAN)
        for kwargs, match in [
            (dict(principal='0', penalty='0'), 'positive'),
            (dict(principal='199.53'), 'exceed'),
            (dict(principal='0', penalty='289.53'), 'exceed'),
            (dict(principal='1', declaration_ref='SYNTHETIC unrelated filing'), 'active declaration'),
            (dict(principal='1', paid=date(2027, 1, 20)), 'chronology'),
            (dict(principal='1', ref=REF), 'declaration number'),
            (dict(principal='1', ref='synthetic   PERSONAL 12001'), 'Duplicate'),
        ]:
            with pytest.raises(RecoveryError, match=match):
                async with db.begin_nested():
                    await receipt(db, c, **dict({'ref': 'SYNTHETIC second'}, **kwargs))
                    await view(db, c)
        with pytest.raises(DBAPIError):
            async with db.begin_nested():
                await db.execute(text("UPDATE payroll_psp_recovery_evidence SET facts='{}'::jsonb WHERE id=:i"),
                                 {'i': first.id})
        with pytest.raises(DBAPIError, match='coordinated native PIT'):
            async with db.begin_nested():
                await db.execute(text("""
                    INSERT INTO payroll_psp_recovery_events
                    (company_id, employee_id, case_id, kind, occurred_on, principal_amount, penalty_amount,
                     evidence_id, source_snapshot, source_sha256, request_key, fingerprint, created_by)
                    SELECT company_id, employee_id, case_id, 'taxpayer_payment', occurred_on, 100, 10,
                           :evidence, source_snapshot, source_sha256, 'SYNTHETIC tamper', fingerprint, created_by
                    FROM payroll_psp_recovery_events WHERE company_id=:co AND case_id=:debt AND kind='annual_transfer'
                """), dict(evidence=first.id, co=c.company.id, debt=c.case.id))
        assert await view(db, c) == original
        assert await snapshot(db, c.company.id) == before


async def test_report_distinguishes_document_dates_and_never_invents_tax_authority_credit(annual_engine):
    async with AsyncSession(annual_engine, expire_on_commit=False) as db:
        c = await seed_recovery(db, violation=True)
        proof = await evidence(db, c, 'annual_declaration', issued=JAN, received=NEXT, facts=dict(
            case_id=c.case.id, tax_year=2026, principal='299.52', penalty='299.52', declaration_reference=REF,
            statement_received_on=JAN, termination_contract_id=None))
        await submit(db, c, proof)
        facts = dict(case_id=c.case.id, principal='100', penalty='0', paid_on=date(2027, 1, 22),
                     accepted_annual_declaration_reference=REF, actual_budget_payment_reference='SYNTHETIC personal 4')
        item = await evidence(db, c, 'personal_repayment', issued=NEXT, received=LATER, facts=facts)
        await db.commit()
        with pytest.raises(RecoveryError, match='receipt date'):
            await view(db, c, JAN)
        with pytest.raises(RecoveryError, match='No independently'):
            await view(db, c, NEXT)
        result = await view(db, c, LATER)
        assert result['declaration'] == dict(evidence_id=proof.id, document_id=proof.document_id,
            statement_received_on=JAN.isoformat(), issued_on=JAN.isoformat(), received_on=NEXT.isoformat())
        row, = result['receipts']
        assert row['evidence_id'] == item.id
        assert (row['paid_on'], row['issued_on'], row['received_on']) == ('2027-01-22', '2027-01-23', '2027-01-26')
        assert result['budget_allocation'] == 'UNVERIFIED' and result['budget_credit_on'] is None
        with pytest.raises(RecoveryError, match='outside its documentary validity'):
            async with db.begin_nested():
                await evidence(db, c, 'personal_repayment', issued=NEXT, received=LATER, valid_from=NEXT,
                    facts={**facts, 'actual_budget_payment_reference': 'SYNTHETIC personal 5'})
                await view(db, c, LATER)
        assert await view(db, c, LATER) == result
