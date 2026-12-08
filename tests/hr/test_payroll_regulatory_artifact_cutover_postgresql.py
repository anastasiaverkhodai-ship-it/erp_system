"""Migrated isolated runtime artifact and retained-history downgrade guard.

All documents/data are synthetic. Owner seeds a transaction; the XML operation
runs as erp_user with the existing isolated evidence fixture baseline ACLs.
This does not certify unchanged production permissions. The fixture verifies
restoration of every added table/column/sequence privilege.
The outer transaction always rolls back, including every synthetic source.
"""
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from test_payroll_psp_cutover_migration_postgresql import (
    _urls, _identity, _permissions, _schema, _acl, _head, _change, _SCRIPT,
)
from test_payroll_regulatory_artifact_postgresql import setup, persist
from app.services.payroll_regulatory_artifact_service import read_regulatory_artifact
from payroll_migrated_evidence_fixtures import migrated_evidence_engine

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    __import__('os').getenv('RUN_POSTGRES_E2E') != '1',
    reason='Actual migrated isolated PostgreSQL required')]


@pytest.mark.parametrize("migrated_evidence_engine", ["regulatory_artifact"], indirect=True)
async def test_migrated_runtime_xml_and_populated_history_downgrade_preservation(migrated_evidence_engine):
    _, owner_url = _urls()
    owner = create_async_engine(owner_url, poolclass=NullPool)
    migration = _SCRIPT.get_revision('p13regxml261208').module
    try:
        async with owner.connect() as conn:
            await _identity(conn, owner_url.database, 'anastasia')
            schema_before, acl_before, head_before = await _schema(conn), await _acl(conn), await _head(conn)
            count_before = await conn.scalar(text('SELECT count(*) FROM payroll_regulatory_artifacts'))
            await conn.rollback()
            outer = await conn.begin()
            try:
                async with AsyncSession(conn, expire_on_commit=False, join_transaction_mode='create_savepoint') as db:
                    case = await setup(db, paid=True)
                    await conn.execute(text('SET CONSTRAINTS ALL IMMEDIATE'))
                    await conn.execute(text('SET LOCAL ROLE erp_user'))
                    await _permissions(conn)
                    output = await persist(db, case)
                    await db.commit()
                    retained = await read_regulatory_artifact(db, company_id=case.company.id, artifact_id=output['id'])
                    saved = (bytes(retained.xml_bytes), retained.artifact_sha256, retained.source_sha256)
                    assert output['created'] and output['official_generation'] == 'BLOCKED'
                    await db.commit()
                    await conn.execute(text('RESET ROLE'))
                    with pytest.raises(DBAPIError, match='Retained internal XML history blocks downgrade'):
                        async with conn.begin_nested():
                            await _change(conn, migration.downgrade)
                    assert await _schema(conn) == schema_before
                    assert await _acl(conn) == acl_before
                    assert await _head(conn) == head_before
                    retained = await read_regulatory_artifact(db, company_id=case.company.id, artifact_id=output['id'])
                    assert (bytes(retained.xml_bytes), retained.artifact_sha256, retained.source_sha256) == saved
                    await db.commit()
            finally:
                await outer.rollback()
            assert await conn.scalar(text('SELECT count(*) FROM payroll_regulatory_artifacts')) == count_before
            assert await _schema(conn) == schema_before
            assert await _acl(conn) == acl_before
            assert await _head(conn) == head_before
    finally:
        await owner.dispose()
