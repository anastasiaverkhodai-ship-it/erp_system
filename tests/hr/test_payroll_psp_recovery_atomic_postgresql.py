"""Actual recovery draft-to-posted atomicity, including released SAVEPOINTs.

All documents/amounts/authorities are synthetic fixture evidence, not approvals.
No database was executed by the preparing agent.
"""
import os
from dataclasses import asdict
from decimal import Decimal as D
from uuid import uuid4
import pytest
from sqlalchemy import select,text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from test_employee_foundation import employee_engine
from test_payroll_tax_policy_corrections_postgresql import tax_engine
from test_payroll_psp_claims_postgresql import psp_engine
from test_payroll_income_classification_postgresql import classification_engine,minimum_month_engine
from test_payroll_psp_recovery_postgresql import recovery_engine,seed_recovery,collect,ON
from app.models.journal_entry import JournalEntry
from app.models.journal_entry_line import JournalEntryLine
from app.models.payroll_psp_recovery import PayrollPSPRecoveryReview as Review,PayrollPSPRecoveryEvent as Event
from app.schemas.payroll_psp_recovery import RecoveryReviewCreate,RecoveryCollectionCreate
from app.services.payroll_psp_recovery_service import review_recovery_case,recovery_position
from app.services.payroll_psp_recovery_collection import capture_income_capacity
from app.services.payroll_psp_recovery_plan import plan_collection
from app.services.payroll_tax_policy_correction_source import canonical,source_hash,snapshot_row
from app.services.accounting_posting import post_journal_entry
from app.services.accounting_account_roles import AccountingAccountRole as Role
from app.services.accounting_account_role_resolver import resolve_company_account_roles

pytestmark=[pytest.mark.asyncio,pytest.mark.skipif(os.getenv('RUN_POSTGRES_E2E')!='1',reason='Disposable PostgreSQL required')]


async def manual_journal(db,c,*,recognition,posted):
 roles=await resolve_company_account_roles(db,company_id=c.company.id,roles=(Role.PAYROLL_NET_PAYABLE,))
 net=roles[Role.PAYROLL_NET_PAYABLE].id
 debit,credit=(c.receivable.id,net) if recognition else (net,c.receivable.id)
 journal=JournalEntry(company_id=c.company.id,entry_date=ON,status='draft',created_by=c.reviewer.id,
  description='SYNTHETIC pre-existing standalone manual journal atomicity test')
 journal.lines=[JournalEntryLine(line_no=1,account_id=debit,debit=D('299.52'),credit=D(0),description='SYNTHETIC exact debit'),
  JournalEntryLine(line_no=2,account_id=credit,debit=D(0),credit=D('299.52'),description='SYNTHETIC exact credit')]
 db.add(journal);await db.flush()
 if posted:await post_journal_entry(db,c.company.id,journal.id)
 return journal


def review_row(c,journal):
 return Review(company_id=c.company.id,case_id=c.case.id,reviewed_fingerprint=c.case.fingerprint,
  reviewed_source_sha256=c.case.source_sha256,recognition_journal_id=journal.id,
  employee_receivable_account_id=c.receivable.id,penalty_liability_account_id=None,
  review_reference='SYNTHETIC independent exact request review',reviewed_by=c.reviewer.id)


@pytest.mark.parametrize('refresh_xmin',[False,True])
async def test_preposted_recognition_is_rejected_even_after_noop_update(recovery_engine,refresh_xmin):
 async with AsyncSession(recovery_engine,expire_on_commit=False) as db:
  c=await seed_recovery(db,review=False)
  journal=await manual_journal(db,c,recognition=True,posted=True);await db.commit()
  with pytest.raises(DBAPIError,match='draft journal before atomic posting'):
   async with db.begin_nested():
    if refresh_xmin:
     # Existing c059 deliberately permits a no-op on a finalized header.
     # Refreshing xmin must never turn old posting into this recovery's posting.
     await db.execute(text('UPDATE journal_entries SET description=description WHERE company_id=:co AND id=:id'),{'co':c.company.id,'id':journal.id})
    db.add(review_row(c,journal));await db.flush()
  assert await db.scalar(select(Review.id).where(Review.company_id==c.company.id,Review.case_id==c.case.id)) is None


@pytest.mark.parametrize('refresh_xmin',[False,True])
async def test_preposted_collection_is_rejected_even_after_noop_update(recovery_engine,refresh_xmin):
 async with AsyncSession(recovery_engine,expire_on_commit=False) as db:
  c=await seed_recovery(db,percentage='100',prior_cash='3080')
  journal=await manual_journal(db,c,recognition=False,posted=True);await db.commit()
  data=RecoveryCollectionCreate(income_calculation_id=c.replacement.id,collection_date=ON,
   principal='299.52',penalty='0',authority_evidence_id=c.authority.id,request_key='SYNTHETIC-PREPOSTED-'+uuid4().hex)
  case,review,debt,events,state=await recovery_position(db,company_id=c.company.id,case_id=c.case.id,as_of=ON)
  capacity,income=await capture_income_capacity(db,company_id=c.company.id,case=case,debt=debt,data=data)
  plan=plan_collection(company_id=c.company.id,employee_id=c.employee.id,debt=debt,remaining=state,
   income=capacity,principal=data.principal,penalty=data.penalty)
  assert plan.cash_after==0
  payload={'case_id':case.id,**data.model_dump(mode='json')}
  body=canonical({'schema':'psp-recovery-withholding-source-v1','case':snapshot_row(case),'review':snapshot_row(review),
   'prior_events':[snapshot_row(e) for e in events],'income':income,'plan':asdict(plan),'payload':payload})
  with pytest.raises(DBAPIError,match='draft journal before atomic posting'):
   async with db.begin_nested():
    if refresh_xmin:
     await db.execute(text('UPDATE journal_entries SET description=description WHERE company_id=:co AND id=:id'),{'co':c.company.id,'id':journal.id})
    db.add(Event(company_id=c.company.id,employee_id=c.employee.id,case_id=case.id,kind='withholding',occurred_on=ON,
     principal_amount=data.principal,penalty_amount=data.penalty,income_calculation_id=c.replacement.id,
     journal_entry_id=journal.id,source_snapshot=body,source_sha256=source_hash(body),request_key=data.request_key,
     fingerprint=source_hash(payload),created_by=c.reviewer.id))
    await db.flush()
  assert await db.scalar(select(Event.id).where(Event.company_id==c.company.id)) is None


async def test_native_review_and_collection_survive_released_savepoints(recovery_engine):
 async with AsyncSession(recovery_engine,expire_on_commit=False) as db:
  c=await seed_recovery(db,percentage='100',prior_cash='3080',review=False)
  async with db.begin_nested():
   reviewed=await review_recovery_case(db,company_id=c.company.id,case_id=c.case.id,
    data=RecoveryReviewCreate(review_reference='SYNTHETIC independent review within nested transaction'),actor_id=c.reviewer.id)
  # Both service and outer savepoints have been released. The posted native
  # journal's xmin is a subtransaction ID, not the top-level creation_xid.
  values=(await db.execute(text('SELECT j.status,j.xmin::text AS xmin,r.creation_xid::text AS top FROM journal_entries j JOIN payroll_psp_recovery_reviews r ON r.company_id=j.company_id AND r.recognition_journal_id=j.id WHERE r.id=:id'),{'id':reviewed.id})).one()
  assert values.status=='posted' and int(values.xmin)!=int(values.top)%4294967296
  await db.execute(text('SET CONSTRAINTS ALL IMMEDIATE'));await db.commit()
  async with db.begin_nested():
   event=await collect(db,c,'299.52',cash=False)
  values=(await db.execute(text('SELECT j.status,j.xmin::text AS xmin,e.creation_xid::text AS top FROM journal_entries j JOIN payroll_psp_recovery_events e ON e.company_id=j.company_id AND e.journal_entry_id=j.id WHERE e.id=:id'),{'id':event.id})).one()
  assert values.status=='posted' and int(values.xmin)!=int(values.top)%4294967296
  await db.execute(text('SET CONSTRAINTS ALL IMMEDIATE'));await db.commit()
  assert (await recovery_position(db,company_id=c.company.id,case_id=c.case.id,as_of=ON))[-1].principal_outstanding==0


async def test_review_without_atomic_posting_cannot_complete(recovery_engine):
 async with AsyncSession(recovery_engine,expire_on_commit=False) as db:
  c=await seed_recovery(db,review=False)
  with pytest.raises(DBAPIError,match='posted recovery journal'):
   async with db.begin_nested():
    journal=await manual_journal(db,c,recognition=True,posted=False)
    db.add(review_row(c,journal));await db.flush()
    await db.execute(text('SET CONSTRAINTS ALL IMMEDIATE'))
  assert await db.scalar(select(Review.id).where(Review.company_id==c.company.id,Review.case_id==c.case.id)) is None
