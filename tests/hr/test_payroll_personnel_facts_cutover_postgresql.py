"""Actual migrated runtime, append-only personnel proofs and safe rollback.

All private documents and actors are synthetic. Old source reads/company row
lock use the isolated fixture baseline; new table rights are real migration
rights. This is not a certification of unchanged production ACLs.
"""
from datetime import date
import os
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool
from payroll_migrated_evidence_fixtures import migrated_evidence_engine
from test_payroll_psp_cutover_migration_postgresql import (
    _urls, _identity, _permissions, _schema, _acl, _head, _change, _SCRIPT,
)
from test_payroll_psp_claims_postgresql import setup_case
from test_payroll_personnel_reporting_facts import body
from app.services.payroll_personnel_reporting_fact_service import (
    create_personnel_reporting_fact, review_personnel_reporting_fact,
    load_personnel_reporting_facts, get_personnel_fact, fact_snapshot,
    PersonnelFactError,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.getenv('RUN_POSTGRES_E2E') != '1', reason='Isolated migrated PostgreSQL required')]


@pytest.mark.parametrize('migrated_evidence_engine', ['personnel_facts'], indirect=True)
async def test_migrated_runtime_personnel_review_and_retained_history(migrated_evidence_engine):
    _, owner_url = _urls()
    owner = create_async_engine(owner_url, poolclass=NullPool)
    migration = _SCRIPT.get_revision('p13persfact261208').module
    tables = ('payroll_personnel_reporting_facts', 'payroll_personnel_reporting_fact_reviews')
    try:
        async with owner.connect() as conn:
            await _identity(conn, owner_url.database, 'anastasia')
            schema_before, acl_before, head_before = await _schema(conn), await _acl(conn), await _head(conn)
            counts_before = [await conn.scalar(text('SELECT count(*) FROM '+t)) for t in tables]
            await conn.rollback()
            outer = await conn.begin()
            try:
                async with AsyncSession(conn, expire_on_commit=False, join_transaction_mode='create_savepoint') as db:
                    case = await setup_case(db)
                    await db.commit()
                    await conn.execute(text('SET LOCAL ROLE erp_user'))
                    await _permissions(conn)
                    fact = await create_personnel_reporting_fact(db, company_id=case.company.id,
                        employee_id=case.employee.id, data=body(), actor_id=case.creator.id)
                    with pytest.raises(PersonnelFactError, match='INDEPENDENT'):
                        await review_personnel_reporting_fact(db, company_id=case.company.id,
                            employee_id=case.employee.id, fact_id=fact.id, actor_id=case.creator.id,
                            data=dict(decision='approved', review_reference='SYNTHETIC self-review rejected'))
                    review = await review_personnel_reporting_fact(db, company_id=case.company.id,
                        employee_id=case.employee.id, fact_id=fact.id, actor_id=case.reviewer.id,
                        data=dict(decision='approved', review_reference='SYNTHETIC actual separate document review'))
                    await db.commit()
                    bound = await load_personnel_reporting_facts(db, company_id=case.company.id,
                        employee_id=case.employee.id, date_from=date(2026, 9, 1), date_to=date(2026, 9, 30),
                        required_kinds=('citizenship',))
                    assert bound['facts']['citizenship']['value'] is False
                    assert bound['facts']['citizenship']['proofs'][0]['review']['id'] == review.id
                    assert bound['official_generation'] == 'BLOCKED'
                    retained = fact_snapshot(fact)
                    await db.commit()
                    await conn.execute(text('RESET ROLE'))
                    with pytest.raises(DBAPIError, match='Cannot remove actual personnel documentary'):
                        async with conn.begin_nested():
                            await _change(conn, migration.downgrade)
                    assert await _schema(conn) == schema_before
                    assert await _acl(conn) == acl_before
                    assert await _head(conn) == head_before
                    same = await get_personnel_fact(db, company_id=case.company.id,
                        employee_id=case.employee.id, fact_id=fact.id)
                    assert fact_snapshot(same) == retained
                    await db.commit()
            finally:
                await outer.rollback()
            assert [await conn.scalar(text('SELECT count(*) FROM '+t)) for t in tables] == counts_before
            assert await _schema(conn) == schema_before
            assert await _acl(conn) == acl_before
            assert await _head(conn) == head_before
    finally:
        await owner.dispose()
