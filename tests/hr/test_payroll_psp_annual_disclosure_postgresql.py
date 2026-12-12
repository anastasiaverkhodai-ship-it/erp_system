"""Synthetic annual declarations after native review. Disposable PostgreSQL only."""
from copy import deepcopy
from datetime import date
from decimal import Decimal as D
import os

import pytest
import pytest_asyncio
from sqlalchemy import select, func
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.journal_entry import JournalEntry
from app.models.payroll_psp_recovery import PayrollPSPRecoveryEvent as Event
from app.models.payroll_paid_income import PayrollPaidIncome
from app.schemas.payroll_psp_recovery import (
    RecoveryCaseCreate, RecoveryCollectionCreate, RecoveryExternalEventCreate, RecoveryReversalCreate,
    RecoveryReviewCreate,
)
from app.services.payroll_psp_recalculation_service import request_psp_recalculation, apply_psp_recalculation
from app.services.payroll_psp_recovery_service import request_recovery_case, review_recovery_case, recovery_position
from app.services.payroll_psp_recovery_external import record_external_recovery_event
from app.services.payroll_psp_recovery_collection import collect_recovery_from_salary
from app.services.payroll_psp_recovery_reversal import reverse_recovery_event
from app.services.payroll_psp_recovery_plan import RecoveryError
from app.services.payroll_tax_policy_correction_source import snapshot_row, source_hash, canonical
from test_employee_foundation import employee_engine
from test_payroll_tax_policy_corrections_postgresql import tax_engine, _install_guard_migration, _migration
from test_payroll_psp_claims_postgresql import psp_engine, doc, approve
from test_payroll_income_classification_postgresql import classification_engine, minimum_month_engine
from test_payroll_psp_lifecycle_postgresql import withdraw
from test_payroll_psp_recalculation_postgresql import seed_two_months, command
from test_payroll_psp_recovery_postgresql import recovery_engine, evidence, seed_recovery
from test_payroll_psp_recovery_batch_postgresql import batch_engine
from test_payroll_psp_recovery_advance_postgresql import advance_engine
from test_payroll_psp_cutover_migration_postgresql import _change

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.getenv('RUN_POSTGRES_E2E') != '1', reason='Disposable PostgreSQL required')]
MIGRATION = 'p13annual261212_psp_annual_disclosure.py'
ON = date(2026, 10, 31)
JAN = date(2027, 1, 21)


@pytest_asyncio.fixture
async def annual_engine(advance_engine):
    await _install_guard_migration(advance_engine, MIGRATION)
    yield advance_engine


async def seed_final(db, *, minutes=48, termination=True):
    c = await seed_two_months(db, paid=True, initial_claim=True, ended_on=ON, final_minutes=minutes)
    statement = await doc(db, c, issued=date(2026, 9, 1), received=date(2026, 9, 1), valid_from=date(2026, 9, 1),
                          content=b'SYNTHETIC signed withdrawal from September')
    c.claim = await withdraw(db, c, statement, c.claim)
    await approve(db, c, c.claim, month=date(2026, 9, 1))
    await db.commit()
    data = command(c)
    if termination:
        data['trigger'].update(kind='termination', employment_contract_id=c.contract.id)
        data['trigger'].pop('claim_id')
    requests = await request_psp_recalculation(db, company_id=c.company.id, data=data, actor_id=c.creator.id)
    await apply_psp_recalculation(db, company_id=c.company.id, anchor_request_id=requests[0].id,
                                  actor_id=c.reviewer.id)
    await db.commit()
    account = Account(company_id=c.company.id, code='377PSP', name='SYNTHETIC final settlement',
                      account_type='asset', normal_balance='debit', is_active=True, is_postable=True, is_system=False)
    db.add(account)
    await db.flush()
    receipts = []
    for period in c.periods:
        req = next(row for row in requests if row.payroll_period_id == period.id)
        receipt = await evidence(db, c, 'actual_withholding', issued=ON, received=ON, facts=dict(
            payroll_period_id=period.id, original_calculation_ids=req.source_snapshot['calculation_ids'],
            actual_pit_withheld='0' if minutes == 48 and period.month == 10 else '420.48',
            withholding_date=period.end_date, issuer_employer_key='UA:12345678',
            source_transaction_references=['SYNTHETIC payroll receipt ' + str(period.id)]))
        receipts.append(receipt.id)
    c.authority = await evidence(db, c, 'collection_authority', issued=ON, received=ON, facts=dict(
        applicable_from=ON, applicable_to=None, legal_basis_reference='SYNTHETIC documented collection limit',
        maximum_percentage='20', aggregate_includes_other_deductions=True, taxable_post_tax_income_only=True,
        employee_receivable_account_id=account.id, penalty_liability_account_id=None,
        accounting_basis_reference='SYNTHETIC reviewed recognition and employee receivable policy',
        collection_base_mode='remaining_taxable_post_tax_income'))
    c.case = await request_recovery_case(db, company_id=c.company.id, data=RecoveryCaseCreate(
        employee_id=c.employee.id, kind='pcu_169_4_4', recalculation_anchor_request_id=requests[0].id,
        assessed_on=ON, actual_withholding_evidence_ids=receipts, authority_evidence_id=c.authority.id,
        reason='SYNTHETIC actual underpayment and documentary source', request_key='SYNTHETIC-FINAL-CASE'),
        actor_id=c.creator.id)
    await db.commit()
    c.review = await review_recovery_case(db, company_id=c.company.id, case_id=c.case.id, data=RecoveryReviewCreate(
        review_reference='SYNTHETIC independent debt and accounting review'), actor_id=c.reviewer.id)
    await db.commit()
    assert c.case.principal_amount == (D('317.52') if minutes == 48 else D('599.04'))
    return c


async def declaration(db, c, *, amount=None, on=JAN):
    return await evidence(db, c, 'annual_declaration', issued=on, received=on, facts=dict(
        case_id=c.case.id, tax_year=2026, principal=amount or c.case.principal_amount,
        penalty=c.case.penalty_amount, declaration_reference='SYNTHETIC accepted employee declaration',
        statement_received_on=on, termination_contract_id=c.contract.id if c.case.kind == 'pcu_169_4_4' else None))


async def submit(db, c, proof, key='SYNTHETIC-ANNUAL'):
    return await record_external_recovery_event(db, company_id=c.company.id, case_id=c.case.id,
        data=RecoveryExternalEventCreate(evidence_id=proof.id, request_key=key), actor_id=c.reviewer.id)


async def sql_forgery(db, c, proof, *, match, final=None):
    payload = dict(case_id=c.case.id, evidence_id=proof.id, request_key='SYNTHETIC-ATTACK')
    body = canonical(dict(schema='psp-recovery-annual-disclosure-v2', case=snapshot_row(c.case),
        review=snapshot_row(c.review), evidence=snapshot_row(proof), prior_events=[], payload=payload,
        document=proof.source_snapshot, final_settlement=final))
    with pytest.raises(DBAPIError, match=match):
        async with db.begin_nested():
            db.add(Event(company_id=c.company.id, employee_id=c.employee.id, case_id=c.case.id,
                kind='annual_transfer', occurred_on=date.fromisoformat(proof.facts['statement_received_on']),
                principal_amount=D(proof.facts['principal']), penalty_amount=D(proof.facts['penalty']),
                evidence_id=proof.id, source_snapshot=body, source_sha256=source_hash(body),
                request_key=payload['request_key'], fingerprint=source_hash(payload), created_by=c.reviewer.id))
            await db.flush()


async def test_final_taxable_income_debt_disclosure_reversal_and_preservation(annual_engine):
    async with AsyncSession(annual_engine, expire_on_commit=False) as db:
        c = await seed_final(db)
        paid = select(PayrollPaidIncome).where(PayrollPaidIncome.company_id == c.company.id).order_by(PayrollPaidIncome.id)
        before = [deepcopy(row.snapshot_json) for row in (await db.scalars(paid)).all()]
        assert len(before) == 2
        journals = select(func.count()).select_from(JournalEntry).where(JournalEntry.company_id == c.company.id)
        journal_count = await db.scalar(journals)
        proof = await declaration(db, c)
        await sql_forgery(db, c, proof, match='verified employer-wide', final={'taxable_income': '1.00'})
        row = await submit(db, c, proof)
        await db.commit()
        assert (await submit(db, c, proof)).id == row.id
        assert row.journal_entry_id is None and row.disbursement_id is None
        settlement = row.source_snapshot['final_settlement']
        assert settlement['contract_id'] == c.contract.id and settlement['ended_on'] == ON.isoformat()
        assert D(settlement['taxable_income']) == D('100')
        assert settlement['period_id'] == c.periods[-1].id
        state = (await recovery_position(db, company_id=c.company.id, case_id=c.case.id, as_of=JAN))[-1]
        assert state.principal_outstanding == state.annual_transfer_principal == D('317.52')
        assert state.fully_repaid_on is None
        with pytest.raises(RecoveryError, match='already disclosed'):
            await submit(db, c, proof, key='SYNTHETIC-DUPLICATE')
        with pytest.raises(RecoveryError, match='reconciliation'):
            await collect_recovery_from_salary(db, company_id=c.company.id, case_id=c.case.id, actor_id=c.reviewer.id,
                data=RecoveryCollectionCreate(income_calculation_id=c.calculations[-1].id,
                    collection_date=JAN, principal='1', penalty='0', authority_evidence_id=c.authority.id,
                    request_key='SYNTHETIC-AFTER-DECLARATION'))
        later = date(2027, 1, 25)
        reversal = await evidence(db, c, 'event_reversal', issued=later, received=later, facts=dict(
            event_id=row.id, reversed_on=later, original_source_sha256=row.source_sha256,
            actual_reversal_reference='SYNTHETIC verified cancellation of the declaration'))
        undo = await reverse_recovery_event(db, company_id=c.company.id, case_id=c.case.id,
            data=RecoveryReversalCreate(evidence_id=reversal.id, request_key='SYNTHETIC-CANCEL-DECLARATION'),
            actor_id=c.reviewer.id)
        await db.commit()
        assert undo.journal_entry_id is None and undo.disbursement_id is None
        after = (await recovery_position(db, company_id=c.company.id, case_id=c.case.id, as_of=later))[-1]
        assert after.annual_transfer_principal == 0 and after.principal_outstanding == D('317.52')
        assert after.fully_repaid_on is None and await db.scalar(journals) == journal_count
        assert before == [r.snapshot_json for r in (await db.scalars(paid.execution_options(populate_existing=True))).all()]
        conn = await db.connection()
        with pytest.raises(DBAPIError, match='Cannot remove retained PSP annual disclosure history'):
            async with conn.begin_nested():
                await _change(conn, _migration(MIGRATION).downgrade)
        assert await db.scalar(journals) == journal_count


@pytest.mark.parametrize('variant', ['income', 'prior_review', 'active', 'partial', 'early'])
async def test_disclosure_requires_actual_final_shortfall_and_full_remainder(annual_engine, variant):
    async with AsyncSession(annual_engine, expire_on_commit=False) as db:
        if variant in {'active', 'partial', 'early'}:
            c = await seed_recovery(db)
        else:
            c = await seed_final(db, minutes=1920 if variant == 'income' else 48, termination=variant != 'prior_review')
        proof = await declaration(db, c, amount='10' if variant == 'partial' else None,
                                  on=date(2026, 12, 31) if variant == 'early' else JAN)
        reason = {'early': 'Completed tax year', 'partial': 'exact outstanding'}.get(variant, 'verified final settlement')
        with pytest.raises(RecoveryError, match=reason):
            await submit(db, c, proof)
        sql_reason = {'early': 'completed-year', 'partial': 'exact untransferred'}.get(variant, 'verified employer-wide')
        await sql_forgery(db, c, proof, match=sql_reason)
        assert not await db.scalar(select(func.count()).select_from(Event).where(Event.company_id == c.company.id))
