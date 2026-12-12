"""Full actual migrated schema/ACL/roundtrip gate draft; not run by author.

Uses only the existing strict disposable-database URL validator. No fixture
bypasses real functions, triggers, role permissions or actual DDL.
"""
import importlib.util,os
from types import SimpleNamespace
from pathlib import Path
from datetime import date
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession,create_async_engine
from sqlalchemy.pool import NullPool
from test_payroll_tax_policy_correction_migration_postgresql import _urls,_identity,_head,_acl
from test_payroll_psp_cutover_migration_postgresql import _schema,_change,HISTORY,_SCRIPT
from test_payroll_psp_claims_postgresql import setup_case,doc

pytestmark=[pytest.mark.asyncio,pytest.mark.skipif(os.getenv('RUN_POSTGRES_E2E')!='1',reason='Actual disposable migrated database required')]
ROOT=Path(__file__).resolve().parents[2]
# In scratch this file is copied to the repository before execution.
REVISION='p13psprec261208'
HEAD=_SCRIPT.get_current_head()
TABLES=('payroll_psp_recovery_evidence','payroll_psp_recovery_cases','payroll_psp_recovery_reviews','payroll_psp_recovery_events','payroll_psp_restoration_proofs')

def migration():
 # Exercise every current descendant together; no stale hard-coded head.
 modules=[row.module for row in reversed(list(_SCRIPT.iterate_revisions(HEAD,'p13regxml261208'))) ]
 assert modules[0].revision==REVISION
 def upgrade():
  for module in modules:module.upgrade()
 def downgrade():
  for module in reversed(modules):module.downgrade()
 return SimpleNamespace(upgrade=upgrade,downgrade=downgrade)

async def history(conn):
 return {table:await conn.scalar(text('SELECT md5(coalesce(jsonb_agg(to_jsonb(t) ORDER BY to_jsonb(t)::text)::text,\'[]\')) FROM '+table+' t')) for table,_ in HISTORY}

async def permissions(conn):
 assert await conn.scalar(text('SELECT current_user'))=='erp_user'
 for table in TABLES:
  assert (await conn.execute(text("SELECT has_table_privilege(current_user,:t,'SELECT'),has_table_privilege(current_user,:t,'INSERT'),has_table_privilege(current_user,:t,'UPDATE'),has_table_privilege(current_user,:t,'DELETE'),has_table_privilege(current_user,:t,'TRUNCATE'),has_table_privilege(current_user,:t,'REFERENCES'),has_table_privilege(current_user,:t,'TRIGGER')"),{'t':table})).one()==(True,True,False,False,False,False,False)
  assert (await conn.execute(text("SELECT has_sequence_privilege(current_user,:s,'USAGE'),has_sequence_privilege(current_user,:s,'SELECT'),has_sequence_privilege(current_user,:s,'UPDATE')"),{'s':table+'_id_seq'})).one()==(True,True,False)
  for sql in ('UPDATE '+table+' SET id=id WHERE false','DELETE FROM '+table+' WHERE false'):
   with pytest.raises(DBAPIError) as err:
    async with conn.begin_nested():await conn.execute(text(sql))
   assert getattr(err.value.orig,'sqlstate',None)=='42501'

async def test_real_recovery_roundtrip_preserves_every_old_financial_row_guard_acl_and_head():
 runtime_url,owner_url=_urls();owner=create_async_engine(owner_url,poolclass=NullPool);runtime=create_async_engine(runtime_url,poolclass=NullPool)
 try:
  async with runtime.connect() as conn:
   await _identity(conn,runtime_url.database,'erp_user');await permissions(conn)
  async with owner.connect() as conn:
   await _identity(conn,owner_url.database,'anastasia');assert await _head(conn)==[HEAD]
   for table in TABLES:assert await conn.scalar(text('SELECT count(*) FROM '+table))==0
   before=(await _schema(conn),await _acl(conn),await history(conn));await conn.rollback();transaction=await conn.begin()
   try:
    module=migration();await _change(conn,module.downgrade)
    for table in TABLES:assert await conn.scalar(text('SELECT to_regclass(:t)'),{'t':table}) is None
    await _change(conn,module.upgrade)
    assert (await _schema(conn),await _acl(conn),await history(conn))==before
    assert await _head(conn)==[HEAD]
    await conn.execute(text('SET LOCAL ROLE erp_user'));await permissions(conn);await conn.execute(text('RESET ROLE'))
   finally:await transaction.rollback()
  async with owner.connect() as conn:assert (await _schema(conn),await _acl(conn),await history(conn))==before and await _head(conn)==[HEAD]
 finally:await runtime.dispose();await owner.dispose()

async def test_genuine_uploaded_recovery_document_alone_protects_downgrade_history():
 _,owner_url=_urls();owner=create_async_engine(owner_url,poolclass=NullPool)
 try:
  async with owner.connect() as conn:
   await _identity(conn,owner_url.database,'anastasia');assert await _head(conn)==[HEAD]
   before=await _schema(conn);await conn.rollback();transaction=await conn.begin()
   try:
    async with AsyncSession(bind=conn,expire_on_commit=False,join_transaction_mode='create_savepoint') as db:
     case=await setup_case(db)
     document=await doc(db,case,kind='psp_actual_withholding',issued=date(2026,9,30),received=date(2026,9,30),content=b'SYNTHETIC genuine document-only retained audit source')
     await db.flush();await db.execute(text('SET CONSTRAINTS ALL IMMEDIATE'))
     with pytest.raises(DBAPIError) as err:
      async with conn.begin_nested():await _change(conn,migration().downgrade)
     assert getattr(err.value.orig,'sqlstate',None)=='23514'
     assert await _schema(conn)==before
     assert await conn.scalar(text('SELECT content_sha256 FROM payroll_psp_documents WHERE id=:id'),{'id':document.id})==document.content_sha256
   finally:await transaction.rollback()
 finally:await owner.dispose()
