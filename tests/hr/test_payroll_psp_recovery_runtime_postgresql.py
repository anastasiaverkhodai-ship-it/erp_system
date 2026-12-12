"""Migrated PSP recovery, real runtime role and retained financial history.

Synthetic data only. Old table baseline grants are scoped to this disposable
fixture. The fixture checks that teardown restores the original privileges.
"""
import os
import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool
from payroll_migrated_evidence_fixtures import migrated_evidence_engine
from test_payroll_psp_cutover_migration_postgresql import (
    _urls, _identity, _permissions, _schema, _acl, _head, _change, _SCRIPT,
)
from test_payroll_psp_recovery_postgresql import seed_recovery, collect
from app.models.payroll_paid_income import PayrollPaidIncome
from app.services.payroll_paid_income_service import allocation_from_record, read_paid_income


class CheckedSession(AsyncSession):
    """Check all deferred triggers at every synthetic setup transaction boundary."""

    async def commit(self):
        await self.flush()
        await self.execute(text('SET CONSTRAINTS ALL IMMEDIATE'))
        await self.execute(text('SET CONSTRAINTS ALL DEFERRED'))
        await super().commit()


pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.getenv('RUN_POSTGRES_E2E') != '1', reason='Isolated migrated PostgreSQL required')]


@pytest.mark.parametrize('migrated_evidence_engine', ['psp_recovery'], indirect=True)
async def test_migrated_recovery_runtime_partial_collection_and_protected_history(migrated_evidence_engine):
    _, owner_url = _urls()
    owner = create_async_engine(owner_url, poolclass=NullPool)
    migration = _SCRIPT.get_revision('p13psprec261208').module
    tables = migration.TABLES
    try:
        async with owner.connect() as conn:
            await _identity(conn, owner_url.database, 'anastasia')
            schema_before, acl_before, head_before = await _schema(conn), await _acl(conn), await _head(conn)
            counts_before = [await conn.scalar(text('SELECT count(*) FROM '+t)) for t in tables]
            await conn.rollback()
            outer = await conn.begin()
            try:
                async with CheckedSession(conn, expire_on_commit=False, join_transaction_mode='create_savepoint') as db:
                    case = await seed_recovery(db, percentage='5', prior_cash='1000')
                    await db.commit()
                    await conn.execute(text('SET LOCAL ROLE erp_user'))
                    await _permissions(conn)
                    event = await collect(db, case, '100')
                    await db.commit()
                    record = await db.scalar(select(PayrollPaidIncome).where(
                        PayrollPaidIncome.company_id == case.company.id,
                        PayrollPaidIncome.payroll_disbursement_id == event.disbursement_id))
                    body = allocation_from_record(record)
                    assert body['schema'] == 'PAYROLL_PAID_INCOME_V2'
                    assert body['cash'] == '2279.52'
                    result = await read_paid_income(db, company_id=case.company.id,
                        payroll_calculation_id=case.replacement.id)
                    assert result['gross_paid_by_month'] == {'2026-09': '4000.00'}
                    retained = record.snapshot_json
                    await db.commit()
                    await conn.execute(text('RESET ROLE'))
                    with pytest.raises(DBAPIError, match='Cannot remove actual PSP recovery audit history'):
                        async with conn.begin_nested():
                            await _change(conn, migration.downgrade)
                    assert await _schema(conn) == schema_before
                    assert await _acl(conn) == acl_before
                    assert await _head(conn) == head_before
                    await db.refresh(record)
                    assert record.snapshot_json == retained
                    await db.commit()
            finally:
                await outer.rollback()
            assert [await conn.scalar(text('SELECT count(*) FROM '+t)) for t in tables] == counts_before
            assert await _schema(conn) == schema_before
            assert await _acl(conn) == acl_before
            assert await _head(conn) == head_before
    finally:
        await owner.dispose()
