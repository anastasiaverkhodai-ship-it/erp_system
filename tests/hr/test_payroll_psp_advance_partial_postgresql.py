"""Synthetic automatic advance, ordinary partial payment, later recovery. Isolated PostgreSQL."""
from copy import deepcopy
from decimal import Decimal as D
import os

import pytest
import pytest_asyncio
from sqlalchemy import select, text, func
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.payroll_psp_recovery import PayrollPSPRecoveryEvent as Event
from app.models.payroll_paid_income import PayrollPaidIncome
from app.models.payroll_disbursement import PayrollDisbursement
from app.services.payroll_disbursement_service import (
    PayrollDisbursementError, create_payroll_disbursement, reverse_payroll_disbursement_journal,
)
from app.services.payroll_paid_income_service import allocation_from_record, read_paid_income
from app.services.payroll_psp_recovery_service import recovery_position
from test_employee_foundation import employee_engine
from test_payroll_tax_policy_corrections_postgresql import tax_engine, _install_guard_migration, _migration
from test_payroll_psp_claims_postgresql import psp_engine
from test_payroll_income_classification_postgresql import classification_engine, minimum_month_engine
from test_payroll_psp_recovery_postgresql import recovery_engine
from test_payroll_psp_recovery_batch_postgresql import batch_engine, seed_batch, collect_batch, PAYDAY
from test_payroll_psp_recovery_advance_postgresql import advance_engine, post_advance
from test_payroll_psp_recovery_paid_postgresql import paid
from test_payroll_psp_cutover_migration_postgresql import _change

MIGRATION = 'p13debtadv261212_recovery_advance_partial_payment.py'
pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.getenv('RUN_POSTGRES_E2E') != '1', reason='Disposable PostgreSQL required')]


@pytest_asyncio.fixture
async def mixed_engine(advance_engine):
    await _install_guard_migration(advance_engine, MIGRATION)
    yield advance_engine


async def seed(db):
    c = await seed_batch(db, before_finalization=post_advance, prior_cash=D('770'))
    c.old_paid = (await db.scalars(select(PayrollPaidIncome).where(
        PayrollPaidIncome.company_id == c.company.id,
        PayrollPaidIncome.payroll_disbursement_id == c.partial.id))).one()
    assert c.old_paid.created_at < c.case.created_at
    old_body = allocation_from_record(c.old_paid)
    assert old_body['previous_sources'] == [dict(advance_id=c.advance.id, journal_id=c.advance_posting.id)]
    assert old_body['allocation'] == dict(gross='1000.00', pit='180.00', levy='50.00', net='770.00')
    return c


async def test_two_prior_sources_consumed_once_preserved_and_protected(mixed_engine):
    async with AsyncSession(mixed_engine, expire_on_commit=False) as db:
        c = await seed(db)
        cid, prior_id = c.company.id, c.partial.id
        old_advance, old_payment = c.advance.calculation_snapshot_json, c.old_paid.snapshot_json
        # The old single-source checker must still reject this record in isolation.
        with pytest.raises(DBAPIError, match='Prior advance requires coordinated'):
            async with db.begin_nested():
                await db.scalar(text('SELECT erp_pspr_old_paid_record(rec) FROM payroll_paid_income rec '
                                     'WHERE rec.company_id=:co AND rec.id=:pid'), dict(co=cid, pid=c.old_paid.id))
        event = await collect_batch(db, c, '100.00')
        await db.commit()
        assert (await collect_batch(db, c, '100.00')).id == event.id
        body = await paid(db, event)
        assert D(body['cash']) == D('1363.00')
        assert body['allocation'] == dict(gross='1900.00', pit='342.00', levy='95.00', net='1463.00')
        source = body['recovery_paid_source']
        assert [p['kind'] for p in source['previous_sources']] == ['advance', 'payment']
        assert [p['source_key'] for p in source['previous_allocations']] == [
            f'advance:{c.advance.id}', f'payment:{prior_id}']
        assert source['result']['settlement']['recovery_other_income_principal'] == '100.00'
        state = (await recovery_position(db, company_id=cid, case_id=c.case.id, as_of=PAYDAY))[-1]
        assert state.principal_outstanding == D('499.04') and state.fully_repaid_on is None
        review = await read_paid_income(db, company_id=cid, payroll_calculation_id=c.income_id)
        assert review['status'] == 'COMPLETE' and len(review['rows']) == 3
        assert review['gross_paid_by_month'] == {'2026-11': '4000.00'}
        actor = c.creator.id
        with pytest.raises(DBAPIError, match='Prior payroll payment is bound'):
            async with db.begin_nested():
                await reverse_payroll_disbursement_journal(db, company_id=cid, payroll_disbursement_id=prior_id,
                                                           reversal_date=PAYDAY, reversed_by=actor)
        conn = await db.connection()
        with pytest.raises(DBAPIError, match='Cannot remove retained mixed recovery settlement history'):
            async with conn.begin_nested():
                await _change(conn, _migration(MIGRATION).downgrade)
        await db.refresh(c.advance)
        await db.refresh(c.old_paid)
        assert c.advance.calculation_snapshot_json == old_advance and c.old_paid.snapshot_json == old_payment


async def test_debt_recognition_still_prevents_another_ordinary_payment(mixed_engine):
    async with AsyncSession(mixed_engine, expire_on_commit=False) as db:
        c = await seed(db)
        cid = c.company.id
        with pytest.raises(PayrollDisbursementError, match='Outstanding PSP recovery'):
            await create_payroll_disbursement(db, company_id=cid, payroll_calculation_id=c.income_id,
                bank_account_id=c.bank.id, amount=D('10'), payment_date=PAYDAY,
                created_by=c.creator.id, request_key='SYNTHETIC-NOT-COORDINATED')
        assert await db.scalar(select(func.count()).select_from(Event).where(Event.company_id == cid)) == 0


@pytest.mark.parametrize('forgery', ['payment', 'advance', 'ordering'])
async def test_rehashed_mixed_history_substitutions_cannot_commit(mixed_engine, monkeypatch, forgery):
    import app.services.payroll_psp_recovery_paid_source as sources
    original = sources.capture_recovery_paid_source
    async with AsyncSession(mixed_engine, expire_on_commit=False) as db:
        c = await seed(db)
        cid, income_id = c.company.id, c.income_id

        async def change(*args, **kwargs):
            result = deepcopy(await original(*args, **kwargs))
            if forgery == 'payment':
                result['previous_sources'][1]['payment_id'] += 1
            elif forgery == 'advance':
                result['previous_allocations'][0]['allocation'].update(pit='199.00', levy='54.00')
            else:
                result['previous_sources'].reverse()
            return result

        monkeypatch.setattr(sources, 'capture_recovery_paid_source', change)
        with pytest.raises(DBAPIError, match='Actual prior paid-income source|Prior advance allocation differs'):
            await collect_batch(db, c, '100.00')
            await db.commit()
        await db.rollback()
        assert await db.scalar(select(func.count()).select_from(Event).where(Event.company_id == cid)) == 0
        assert await db.scalar(select(func.count()).select_from(PayrollDisbursement).where(
            PayrollDisbursement.company_id == cid, PayrollDisbursement.payroll_calculation_id == income_id)) == 1
