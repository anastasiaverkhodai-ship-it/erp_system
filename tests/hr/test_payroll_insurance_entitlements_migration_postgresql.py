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
async def test_entitlement_real_migration_preserves_history():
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
    path = Path('alembic/versions/p13ins261129_documented_insurance_entitlements.py')
    spec = importlib.util.spec_from_file_location('entitlement_migration', path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = create_async_engine(owner, poolclass=NullPool)
    async def change(conn, operation):
        def execute(sync):
            with Operations.context(MigrationContext.configure(sync)):
                operation()
        await conn.run_sync(execute)
    async def constraint(conn):
        return await conn.scalar(text("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname='ck_payroll_insurance_entitlement' AND conrelid='public.payroll_insurance_evidence'::regclass"))
    try:
        async with engine.connect() as conn:
            assert await conn.scalar(text('SELECT current_database()')) == runtime.database
            await conn.rollback()
            tx = await conn.begin()
            try:
                before = await constraint(conn)
                assert 'eligible_blood_donor' in before
                # Empty downgrade and upgrade really alter the database constraint.
                await change(conn, migration.downgrade)
                assert 'eligible_blood_donor' not in await constraint(conn)
                await change(conn, migration.upgrade)
                assert await constraint(conn) == before
                async with AsyncSession(bind=conn, expire_on_commit=False) as db:
                    company, contract, actor = await seed_deduction_ledger_identity(db)
                    employee = await db.scalar(text('SELECT employee_id FROM employment_contracts WHERE id=:id'), {'id': contract})
                    for i, code in enumerate(('maidan_victim', 'fallen_veteran_defender_family',
                            'nazi_persecution_victim', 'eligible_blood_donor')):
                        db.add(PayrollInsuranceEvidence(company_id=company, employee_id=employee,
                            case_start=date(2026,9,28), total_service_months=12, service_days=0,
                            recent_service_months=12, entitlement=code,
                            entitlement_reference='Documented case-specific qualifying evidence',
                            document_reference='Service statement', issued_on=date(2026,9,28),
                            request_key=f'migration-entitlement-{i}', request_fingerprint=str(i)*64,
                            status='pending', created_by=actor))
                    await db.flush()
                    with pytest.raises(DBAPIError, match='entitlement history must be preserved'):
                        async with conn.begin_nested():
                            await change(conn, migration.downgrade)
                    assert await constraint(conn) == before
                    for assignment, constraint_name in (("entitlement='unsupported'", 'ck_payroll_insurance_entitlement'),
                            ("entitlement_reference=NULL", 'ck_payroll_insurance_entitlement_ref')):
                        with pytest.raises(DBAPIError, match=constraint_name):
                            async with conn.begin_nested():
                                await conn.execute(text(f"UPDATE payroll_insurance_evidence SET {assignment} WHERE company_id=:company"), {'company':company})
                    assert await db.scalar(text('SELECT count(*) FROM payroll_insurance_evidence WHERE company_id=:company'), {'company': company}) == 4
            finally:
                await tx.rollback()
        async with engine.connect() as verification:
            assert await verification.scalar(text('SELECT count(*) FROM companies WHERE id=:id'), {'id':company}) == 0
    finally:
        await engine.dispose()
