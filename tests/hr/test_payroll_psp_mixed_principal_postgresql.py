"""Two corrected months, explicit independent attribution and immutable actual postings."""
from copy import deepcopy
from decimal import Decimal as D
import os

import pytest
import pytest_asyncio
from sqlalchemy import select, func, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.journal_entry import JournalEntry
from app.models.payroll_psp_recovery import PayrollPSPRecoveryEvent as Event
from app.models.payroll_disbursement import PayrollDisbursement
from app.schemas.payroll_psp_recovery import RecoveryReversalCreate
from app.services.payroll_psp_recovery_reversal import reverse_recovery_event
from app.services.payroll_psp_recovery_service import recovery_position
from app.services.payroll_paid_income_calculation import PaidIncomeError
from app.services.payroll_psp_recovery_plan import RecoveryError
from test_employee_foundation import employee_engine
from test_payroll_tax_policy_corrections_postgresql import tax_engine, _install_guard_migration, _migration
from test_payroll_psp_claims_postgresql import psp_engine
from test_payroll_income_classification_postgresql import classification_engine, minimum_month_engine
from test_payroll_psp_recovery_postgresql import recovery_engine, evidence
from test_payroll_psp_recovery_paid_postgresql import paid
from test_payroll_psp_recovery_batch_postgresql import batch_engine, seed_batch, collect_batch, PAYDAY
from test_payroll_psp_recovery_advance_postgresql import advance_engine
from test_payroll_psp_advance_partial_postgresql import mixed_engine
from test_payroll_psp_cutover_migration_postgresql import _change

MIGRATION = 'p13mixed261213_reviewed_principal.py'
pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.environ.get('RUN_POSTGRES_E2E') != '1', reason='Disposable PostgreSQL required')]


@pytest_asyncio.fixture
async def split_engine(mixed_engine):
    await _install_guard_migration(mixed_engine, MIGRATION)
    yield mixed_engine


async def prepare(db, own, other, *, defect=None):
    c = await seed_batch(db, settle_both=False)
    members = sorted(c.case.source_snapshot['members'], key=lambda m: m['request']['payroll_period_id'])
    first, second = [m['revisions'][0] for m in members]
    c.income_id = second['replacement_calculation_id']
    if defect == 'no_source':
        return c
    split = dict(case_id=c.case.id, income_calculation_id=c.income_id,
        collection_date=PAYDAY, revisions=[
            dict(revision_id=second['id'], principal=own),
            dict(revision_id=first['id'], principal=other)])
    if defect == 'wrong_revision':
        split['revisions'][0]['revision_id'] += 100000
    if defect == 'wrong_income':
        split['income_calculation_id'] = first['replacement_calculation_id']
    if defect == 'wrong_day':
        split['collection_date'] = PAYDAY.replace(day=29)
    c.authority = await evidence(db, c, 'collection_authority', issued=PAYDAY.replace(day=28),
        received=PAYDAY.replace(day=28), facts=dict(c.authority.facts, allocation=split))
    await db.commit()
    return c


@pytest.mark.parametrize('own,other', [('299.52', '299.52'), ('65.12', '34.88'), ('0.00', '100.00')])
async def test_exact_authorized_split_preserves_cash_taxes_and_reversal(split_engine, own, other):
    async with AsyncSession(split_engine, expire_on_commit=False) as db:
        c = await prepare(db, own, other)
        total = D(own) + D(other)
        event = await collect_batch(db, c, total)
        await db.commit()
        assert (await collect_batch(db, c, total)).id == event.id
        record = await paid(db, event)
        target = record['recovery_paid_source']['debt_target']
        assert target['scope'] == 'reviewed_mixed_earnings_v1'
        assert target['own_principal'] == own
        assert {r['same_income']: r['principal_collected'] for r in target['revisions']} == {True: own, False: other}
        assert record['allocation'] == dict(gross='4000.00', pit=str(D('420.48') + D(own)),
                                             levy='200.00', net=str(D('3379.52') - D(own)))
        payment = await db.get(PayrollDisbursement, event.disbursement_id)
        assert payment.amount == D('3379.52') - total
        assert D(record['cash']) == payment.amount
        position = dict(company_id=c.company.id, case_id=c.case.id, as_of=PAYDAY)
        assert (await recovery_position(db, **position))[-1].principal_outstanding == D('599.04') - total
        assert (await db.get(JournalEntry, event.journal_entry_id)).status == 'posted'
        assert await db.scalar(text('SELECT sum(debit) FROM journal_entry_lines WHERE journal_entry_id=:id'),
                               dict(id=event.journal_entry_id)) == total
        await db.commit()
        async with split_engine.connect() as conn:
            with pytest.raises(DBAPIError, match='retained mixed principal'):
                await _change(conn, _migration(MIGRATION).downgrade)
            await conn.rollback()
        rev = await evidence(db, c, 'event_reversal', issued=PAYDAY, received=PAYDAY,
            facts=dict(event_id=event.id, reversed_on=PAYDAY, original_source_sha256=event.source_sha256,
                       actual_reversal_reference='SYNTHETIC recorded bank and recovery reversal'))
        action = dict(company_id=c.company.id, case_id=c.case.id, actor_id=c.reviewer.id,
            data=RecoveryReversalCreate(evidence_id=rev.id, request_key='SYNTHETIC-RESTORE-MIXED'))
        undo = await reverse_recovery_event(db, **action)
        await db.commit()
        assert (await reverse_recovery_event(db, **action)).id == undo.id
        assert (await recovery_position(db, **position))[-1].principal_outstanding == D('599.04')
        await db.refresh(payment)
        assert payment.reversed_on == PAYDAY
        assert await paid(db, event) == record


@pytest.mark.parametrize('defect', ['no_source', 'wrong_revision', 'wrong_income', 'wrong_day',
                                    'mismatch', 'above_revision', 'insufficient', 'resealed'])
async def test_split_rejects_missing_inapplicable_excess_and_forged_source(split_engine, defect, monkeypatch):
    async with AsyncSession(split_engine, expire_on_commit=False) as db:
        c = await prepare(db, '300.00' if defect == 'above_revision' else '60.00', '40.00', defect=defect)
        co = c.company.id
        async def counts():
            return [await db.scalar(select(func.count(m.id)).where(m.company_id == co))
                    for m in (Event, JournalEntry, PayrollDisbursement)]
        before = await counts()
        principal = {'mismatch': '100.01', 'above_revision': '340.00', 'insufficient': '600.00'}.get(defect, '100.00')
        if defect == 'resealed':
            from app.services import payroll_psp_recovery_paid_source as sources
            original = sources.capture_recovery_paid_source

            async def forged(*args, **kwargs):
                proof = deepcopy(await original(*args, **kwargs))
                proof['debt_target']['revisions'][0]['principal_collected'] = '40.01'
                return proof

            monkeypatch.setattr(sources, 'capture_recovery_paid_source', forged)
        with pytest.raises(DBAPIError if defect == 'resealed' else (PaidIncomeError, RecoveryError)) as caught:
            await collect_batch(db, c, principal)
            await db.commit()
        if defect == 'resealed':
            assert 'original earning debt' in str(caught.value)
        elif defect != 'insufficient':
            assert 'split' in str(caught.value).lower() or 'allocation' in str(caught.value).lower()
        await db.rollback()
        assert await counts() == before

async def test_partial_split_then_other_income_collects_only_remainder(split_engine):
    from app.schemas.payroll_psp_recovery import RecoveryCollectionCreate
    from app.services.payroll_psp_recovery_collection import collect_recovery_from_salary
    async with AsyncSession(split_engine, expire_on_commit=False) as db:
        c = await prepare(db, '65.12', '34.88')
        november = next(row for row in (await db.execute(text(
            'SELECT id FROM payroll_calculations WHERE company_id=:co AND payroll_period_id IN '
            '(SELECT id FROM payroll_periods WHERE company_id=:co AND month=11)'), {'co': c.company.id})).scalars())
        first = await collect_batch(db, c, '100.00')
        await db.commit()
        first_record = await paid(db, first)
        action = dict(company_id=c.company.id, case_id=c.case.id, actor_id=c.reviewer.id)
        params = dict(income_calculation_id=november, collection_date=PAYDAY, penalty='0',
                      bank_account_id=c.bank.id, request_key='SYNTHETIC-close-exact-remainder',
                      authority_evidence_id=c.case.payload['authority_evidence_id'])
        with pytest.raises(RecoveryError):
            await collect_recovery_from_salary(db, **action, data=RecoveryCollectionCreate(
                principal='499.05', **params))
        data = RecoveryCollectionCreate(principal='499.04', **params)
        event = await collect_recovery_from_salary(db, **action, data=data)
        await db.commit()
        assert (await collect_recovery_from_salary(db, **action, data=data)).id == event.id
        assert (await paid(db, event))['allocation'] == dict(
            gross='4000.00', pit='720.00', levy='200.00', net='3080.00')
        assert (await db.get(PayrollDisbursement, event.disbursement_id)).amount == D('2580.96')
        assert (await recovery_position(db, company_id=c.company.id, case_id=c.case.id,
                                        as_of=PAYDAY))[-1].principal_outstanding == 0
        assert first_record == await paid(db, first)


async def test_earmarked_insurance_account_is_not_a_source_for_an_unrelated_salary(split_engine):
    from app.models.account import Account
    from app.models.payroll_insurance_funding import PayrollInsuranceFunding as Funding
    from test_payroll_insurance_funding import receipt
    async with AsyncSession(split_engine, expire_on_commit=False) as db:
        c = await prepare(db, '60.00', '40.00')
        co = c.company.id
        receivable = await db.scalar(select(Account.id).where(Account.company_id == co, Account.code == '378'))
        journal = await receipt(db, c.company, c.creator, {'378': receivable}, c.bank, D('100.00'))
        # A previously designated bank is identified by its recorded receipt,
        # not its chart number or name. Even a single designation is enough.
        db.add(Funding(company_id=co, journal_entry_id=journal.id, bank_account_id=c.bank.id,
            request_key='synthetic-restricted-receipt', request_fingerprint='c' * 64, amount=D('100.00'),
            document_reference='SYNTHETIC existing funding receipt',
            separate_account_reference='SYNTHETIC insurance account', created_by=c.creator.id))
        await db.commit()
        with pytest.raises(RecoveryError, match='special account'):
            await collect_batch(db, c, '100.00')
        await db.rollback()
        assert not await db.scalar(select(func.count(Event.id)).where(Event.company_id == co))
        assert not await db.scalar(select(func.count(PayrollDisbursement.id)).where(PayrollDisbursement.company_id == co))


@pytest.mark.parametrize('period', ['expired', 'future', 'exact', 'sql_expired', 'sql_future'])
async def test_reviewed_document_itself_must_cover_collection_day(split_engine, monkeypatch, period):
    from datetime import timedelta
    from test_payroll_psp_recovery_postgresql import doc as create_doc
    from app.services import payroll_psp_recovery_service as service

    async def dated_document(*args, **kwargs):
        if kwargs.get('kind') == 'psp_collection_authority' and kwargs.get('issued') == PAYDAY.replace(day=28):
            kwargs['valid_from'] = PAYDAY + timedelta(days=1) if period.endswith('future') else PAYDAY.replace(day=28)
            if period.endswith('expired'):
                kwargs['valid_to'] = PAYDAY - timedelta(days=1)
            if period == 'exact':
                kwargs['valid_from'] = kwargs['valid_to'] = PAYDAY
        return await create_doc(*args, **kwargs)

    monkeypatch.setitem(evidence.__globals__, 'doc', dated_document)
    async with AsyncSession(split_engine, expire_on_commit=False) as db:
        if period == 'exact':
            c = await prepare(db, '60.00', '40.00')
            event = await collect_batch(db, c, '100.00')
            await db.commit()
            assert event.principal_amount == D('100.00')
            assert (await db.get(PayrollDisbursement, event.disbursement_id)).amount == D('3279.52')
            return
        if period.startswith('sql_'):
            monkeypatch.setattr(service, 'document_covers', lambda *_: True)
            error, match = DBAPIError, 'Reviewed allocation must identify'
        else:
            error, match = RecoveryError, 'allocation date'
        with pytest.raises(error, match=match):
            await prepare(db, '60.00', '40.00')
        await db.rollback()


@pytest.mark.parametrize('layer', ['service', 'sql'])
async def test_payment_rechecks_authority_without_a_split(split_engine, monkeypatch, layer):
    from datetime import timedelta
    from app.services import payroll_psp_recovery_collection as collection

    async with AsyncSession(split_engine, expire_on_commit=False) as db:
        c = await seed_batch(db, settle_both=False)
        co = c.company.id
        c.authority = await evidence(db, c, 'collection_authority', issued=PAYDAY.replace(day=28),
            received=PAYDAY.replace(day=28), valid_from=PAYDAY + timedelta(days=1), facts=c.authority.facts)
        await db.commit()
        async def counts():
            return [await db.scalar(select(func.count(m.id)).where(m.company_id == co))
                    for m in (Event, JournalEntry, PayrollDisbursement)]
        before = await counts()
        if layer == 'sql':
            monkeypatch.setattr(collection, 'document_covers', lambda *_: True)
            error, match = DBAPIError, 'document does not cover payment date'
        else:
            error, match = RecoveryError, 'applicable collection authority'
        with pytest.raises(error, match=match):
            await collect_batch(db, c, '100.00')
            await db.commit()
        await db.rollback()
        assert await counts() == before
