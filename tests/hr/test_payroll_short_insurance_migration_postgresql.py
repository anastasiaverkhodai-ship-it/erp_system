"""Real transactional DDL: preserve new entitlement evidence on downgrade."""
import importlib.util
import os
import re
from datetime import date
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool
from payroll_migrated_evidence_fixtures import seed_deduction_ledger_identity
from app.models.payroll_insurance_evidence import PayrollInsuranceEvidence


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv('RUN_POSTGRES_E2E') != '1', reason='Isolated PostgreSQL required')
async def test_short_insurance_real_migration_preserves_history():
    runtime = make_url(os.environ['DATABASE_URL'])
    owner = make_url(os.environ['ERP_TEST_OBSERVER_DATABASE_URL'])
    assert re.fullmatch(r'erp_r3_copy_[0-9a-f]{16}', runtime.database or '')
    assert owner.database == runtime.database and owner.username == 'anastasia'
    if "host" in runtime.query:
        from payroll_migrated_evidence_fixtures import require_private_socket
        require_private_socket(runtime, owner)
    else:
        assert runtime.host in ('localhost','127.0.0.1','::1')
        assert owner.host in (None,'localhost','127.0.0.1','::1')
    path = Path('alembic/versions/p13short261130_short_insurance_earnings.py')
    spec = importlib.util.spec_from_file_location('short_insurance_migration', path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = create_async_engine(owner, poolclass=NullPool)
    async def change(conn, operation):
        def execute(sync):
            with Operations.context(MigrationContext.configure(sync)):
                operation()
        await conn.run_sync(execute)
    async def constraint(conn):
        return await conn.scalar(text("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname='ck_payroll_insurance_short_earnings' AND conrelid='public.payroll_insurance_evidence'::regclass"))
    try:
        async with engine.connect() as conn:
            assert await conn.scalar(text('SELECT current_database()')) == runtime.database
            await conn.rollback()
            tx = await conn.begin()
            try:
                before = await constraint(conn)
                assert 'jsonb_typeof' in before
                # Empty downgrade and upgrade really alter the database constraint.
                await change(conn, migration.downgrade)
                assert await constraint(conn) is None
                await change(conn, migration.upgrade)
                assert await constraint(conn) == before
                async with AsyncSession(bind=conn, expire_on_commit=False) as db:
                    from test_payroll_short_insurance_earnings_postgresql import short_setup
                    company_row,user,contract,leave,reviewer,_,evidence=await short_setup(db)
                    company=company_row.id
                    with pytest.raises(DBAPIError,match='Actual short insurance earnings must be preserved'):
                        async with conn.begin_nested():
                            await change(conn,migration.downgrade)
                    assert await constraint(conn)==before
                    assert await db.scalar(text('SELECT count(*) FROM payroll_short_insurance_earnings WHERE company_id=:company'), {'company': company}) == 1
            finally:
                await tx.rollback()
        async with engine.connect() as verification:
            assert await verification.scalar(text('SELECT count(*) FROM companies WHERE id=:id'), {'id':company}) == 0
    finally:
        await engine.dispose()
