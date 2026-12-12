"""Candidate actual-SQL tests; not run by the preparing agent.

Every document, identity, legal ceiling and approval is SYNTHETIC TEST evidence.
The ceiling examples exercise exact reviewed authority, not a legal assertion
that 5/20/100 percent applies to an actual employee. No production approvals.
"""
import os
from copy import deepcopy
from datetime import date
from decimal import Decimal as D
from uuid import uuid4
from unittest.mock import patch
import pytest,pytest_asyncio
from sqlalchemy import select,text,func
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.exc import DBAPIError
from alembic import op
from test_employee_foundation import employee_engine
from test_payroll_tax_policy_corrections_postgresql import tax_engine,_install_guard_migration,_migration
from test_payroll_psp_claims_postgresql import psp_engine,doc,approve,register_claim,load,calculate
from test_payroll_psp_monthly_postgresql import seed_month
from test_payroll_income_classification_postgresql import classification_engine,minimum_month_engine
from test_payroll_psp_lifecycle_postgresql import withdraw
from test_payroll_psp_recalculation_postgresql import _financial_setup
from app.models.account import Account
from app.models.bank_account import BankAccount
from app.models.payroll import PayrollCalculation
from app.models.payroll_psp import PayrollPSPDocument
from app.models.payroll_psp_recovery import PayrollPSPRecoveryCase as Case,PayrollPSPRecoveryReview as Review,PayrollPSPRecoveryEvent as Event,PayrollPSPRestorationProof as Proof
from app.models.payroll_sick_correction_application import PayrollSickPayrollRevision as Revision
from app.models.payroll_statutory import PayrollStatutoryResult as Result
from app.models.payroll_disbursement import PayrollDisbursement as Payment
from app.models.journal_entry import JournalEntry
from app.schemas.payroll_psp_recovery import RecoveryEvidenceCreate,RecoveryCaseCreate,RecoveryReviewCreate,RecoveryCollectionCreate,RestorationCreate,RecoveryReversalCreate
from app.services.payroll_psp_recovery_service import register_recovery_evidence,request_recovery_case,review_recovery_case,recovery_position
from app.services.payroll_psp_recovery_collection import collect_recovery_from_salary
from app.services.payroll_psp_restoration_service import create_restoration_proof
from app.services.payroll_psp_recovery_reversal import reverse_recovery_event
from app.services.payroll_psp_recovery_plan import RecoveryError
from app.services.payroll_psp_claim_context import load_approved_psp_claim_context
from app.services.payroll_psp_recalculation_service import request_psp_recalculation,apply_psp_recalculation
from app.services.payroll_disbursement_service import create_payroll_disbursement,generate_and_post_payroll_disbursement_journal
from app.services.payroll_employee_balance_service import employee_payroll_balance
from app.services.payroll_tax_policy_correction_source import source_hash

pytestmark=[pytest.mark.asyncio,pytest.mark.skipif(os.getenv('RUN_POSTGRES_E2E')!='1',reason='Disposable PostgreSQL required')]
ON=date(2026,9,30)
MIGRATION='p13psprec261208_psp_recovery.py'

@pytest_asyncio.fixture
async def recovery_engine(classification_engine):
 # Reuse the established exact metadata-table/ACL handling for prior guards.
 await _install_guard_migration(classification_engine,'p13pspepi261208_employment_episodes.py')
 execute=op.execute
 def skip_metadata_tables(statement,*args,**kwargs):
  sql=str(statement).strip()
  if sql.startswith('CREATE TABLE payroll_psp_recovery_') or sql.startswith('CREATE TABLE payroll_psp_restoration_proofs'):
   return None  # Exactly the five metadata-owned tables; run every actual guard.
  return execute(statement,*args,**kwargs)
 with patch.object(op,'execute',skip_metadata_tables):await _install_guard_migration(classification_engine,MIGRATION)
 yield classification_engine

async def evidence(db,c,kind,*,facts,issued=ON,received=ON,valid_from=None):
 document=await doc(db,c,kind={'actual_withholding':'psp_actual_withholding','collection_authority':'psp_collection_authority','employer_coverage':'psp_employer_coverage','employer_repayment':'psp_employer_repayment','event_reversal':'psp_recovery_reversal','annual_declaration':'psp_annual_declaration','personal_repayment':'psp_personal_repayment'}[kind],
  issued=issued,received=received,valid_from=valid_from,content=('SYNTHETIC RECOVERY TEST DOCUMENT '+kind+' '+str(facts)).encode())
 return await register_recovery_evidence(db,company_id=c.company.id,employee_id=c.employee.id,
  data=RecoveryEvidenceCreate(document_id=document.id,facts={'kind':kind,**facts},verification_reference='SYNTHETIC actual document independently reviewed; not real normative approval',request_key='SYNTHETIC-EVID-'+uuid4().hex),actor_id=c.reviewer.id)

async def seed_recovery(db,*,violation=False,percentage='20',prior_cash=None,review=True,other_employer=False):
 c=await seed_month(db,claim=True)
 c.contract.start_date=date(2026,9,1);c.company.edrpou='12345678';c.employee.tax_number='1234567890'
 c.periods=[c.period];await db.flush();await _financial_setup(db,c,paid=False,ended_on=None)
 c.bank=await db.scalar(select(BankAccount).where(BankAccount.company_id==c.company.id));original=c.calculations[0]
 if prior_cash is not None:
  payment=await create_payroll_disbursement(db,company_id=c.company.id,payroll_calculation_id=original.id,bank_account_id=c.bank.id,
   payment_date=ON,created_by=c.creator.id,amount=D(prior_cash),request_key='SYNTHETIC-PRIOR-PARTIAL')
  await generate_and_post_payroll_disbursement_journal(db,company_id=c.company.id,payroll_disbursement_id=payment.id,created_by=c.creator.id)
 await db.commit()
 if violation:
  notice=await doc(db,c,issued=ON,received=ON,content=b'SYNTHETIC actual notice of violation from September 2026')
  application=await db.get(PayrollPSPDocument,c.claim.payload['data']['facts']['application_document_id'])
  update=await register_claim(db,c,application,parent=c.claim.id,kind='violation_notice',received=ON,
   events=[dict(kind='verified_169_2_4_violation',occurred_on='2026-09-01',subject_key='employee',document_ids=[notice.id])])
 else:
  statement=await doc(db,c,issued=date(2026,9,1),received=date(2026,9,1),valid_from=date(2026,9,1),content=b'SYNTHETIC actual signed withdrawal from September')
  update=await withdraw(db,c,statement,c.claim)
 await approve(db,c,update,month=date(2026,9,1));await db.commit();c.claim=update
 command=dict(employee_id=c.employee.id,request_key='SYNTHETIC-RECOVERY-BATCH',reason='SYNTHETIC actual reviewed loss of PSP for exact month',correction_date=ON,
  trigger=dict(kind='claim_revision',tax_year=2026,through_month=date(2026,9,1),payroll_period_ids=[c.period.id],claim_id=update.id))
 requests=await request_psp_recalculation(db,company_id=c.company.id,data=command,actor_id=c.creator.id)
 apps=await apply_psp_recalculation(db,company_id=c.company.id,anchor_request_id=requests[0].id,actor_id=c.reviewer.id)
 await db.commit();c.requests=requests;c.replacement=await db.get(PayrollCalculation,apps[0].payroll_calculation_ids[0])
 revision=await db.scalar(select(Revision).where(Revision.company_id==c.company.id,Revision.application_id==apps[0].id))
 assert D(revision.replacement_financial['personal_income_tax'])-D(revision.original_financial['personal_income_tax'])==D('299.52')
 for code,kind in [('377PSP','asset'),('642PSP','liability')]:
  row=Account(company_id=c.company.id,code=code,name='SYNTHETIC documented PSP account',account_type=kind,normal_balance='debit' if kind=='asset' else 'credit',is_active=True,is_postable=True,is_system=False);db.add(row);await db.flush()
  if kind=='asset':c.receivable=row
  else:c.penalty_account=row
 actual=await evidence(db,c,'actual_withholding',facts=dict(payroll_period_id=c.period.id,original_calculation_ids=requests[0].source_snapshot['calculation_ids'],
  actual_pit_withheld=revision.original_financial['personal_income_tax'],withholding_date=ON,issuer_employer_key='UA:12345678',source_transaction_references=['SYNTHETIC real withholding ledger item']))
 c.authority=await evidence(db,c,'collection_authority',facts=dict(applicable_from=ON,applicable_to=None,legal_basis_reference='SYNTHETIC independently verified applicable collection limit',maximum_percentage=percentage,
  aggregate_includes_other_deductions=True,taxable_post_tax_income_only=True,employee_receivable_account_id=c.receivable.id,penalty_liability_account_id=c.penalty_account.id if violation else None,
  accounting_basis_reference='SYNTHETIC actual reviewed recognition and employee receivable policy',collection_base_mode='remaining_taxable_post_tax_income'))
 coverage=None
 if violation:
  context=await load_approved_psp_claim_context(db,company_id=c.company.id,employee_id=c.employee.id,income_month=date(2026,9,1))
  c.violations=sorted(e['event_sha256'] for e in context.proof['lifecycle_events'] if e['kind']=='verified_169_2_4_violation')
  keys=['UA:12345678']+(['UA:87654321'] if other_employer else []);withdrawals={}
  for key in keys:
   withdrawals[key]=(await doc(db,c,issued=ON,received=ON,valid_from=date(2026,9,1),content=('SYNTHETIC actual withdrawal to '+key+' naming violation month September').encode())).id
  coverage=await evidence(db,c,'employer_coverage',facts=dict(violation_ids=c.violations,violation_month=date(2026,9,1),all_employer_keys=keys,all_employers_declared_by_taxpayer=True,withdrawal_document_ids=withdrawals),valid_from=date(2026,9,1))
 c.coverage=coverage
 c.case=await request_recovery_case(db,company_id=c.company.id,data=RecoveryCaseCreate(employee_id=c.employee.id,kind='pcu_169_2_4' if violation else 'pcu_169_4_4',recalculation_anchor_request_id=requests[0].id,assessed_on=ON,
  actual_withholding_evidence_ids=[actual.id],authority_evidence_id=c.authority.id,employer_coverage_evidence_id=coverage.id if coverage else None,violation_claim_id=c.claim.id if violation else None,
  reason='SYNTHETIC complete actual PSP underpayment and documentary source',request_key='SYNTHETIC-CASE'),actor_id=c.creator.id)
 await db.commit()
 if review:
  c.review=await review_recovery_case(db,company_id=c.company.id,case_id=c.case.id,data=RecoveryReviewCreate(review_reference='SYNTHETIC separate actual independent debt/accounting review'),actor_id=c.reviewer.id)
  await db.commit()
 return c

async def collect(db,c,principal,penalty='0',*,cash=True,key='SYNTHETIC-COLLECTION'):
 return await collect_recovery_from_salary(db,company_id=c.company.id,case_id=c.case.id,data=RecoveryCollectionCreate(income_calculation_id=c.replacement.id,
  collection_date=ON,principal=D(principal),penalty=D(penalty),authority_evidence_id=c.authority.id,bank_account_id=c.bank.id if cash else None,request_key=key),actor_id=c.reviewer.id)

async def test_actual_independent_reclassification_partial_legal_collection_and_balances(recovery_engine):
 async with AsyncSession(recovery_engine,expire_on_commit=False) as db:
  c=await seed_recovery(db,percentage='5')
  before=(await recovery_position(db,company_id=c.company.id,case_id=c.case.id,as_of=ON))[-1]
  assert before.principal_outstanding==D('299.52') and before.penalty_outstanding==0
  event=await collect(db,c,'100');await db.commit()
  payment=await db.get(Payment,event.disbursement_id)
  assert payment.amount==D('3279.52') and payment.confirmed_at is not None
  assert (await recovery_position(db,company_id=c.company.id,case_id=c.case.id,as_of=ON))[-1].principal_outstanding==D('199.52')
  balance=await employee_payroll_balance(db,company_id=c.company.id,employee_id=c.employee.id,as_of=ON)
  assert balance['complete'] and balance['balances'][0]['balance']==0
  assert (await collect(db,c,'100')).id==event.id
  with pytest.raises(ValueError):await collect(db,c,'199.52',key='SYNTHETIC-NO-INCOME-LEFT')

async def test_limit_cannot_be_bypassed_by_already_reduced_statutory_net(recovery_engine):
 async with AsyncSession(recovery_engine,expire_on_commit=False) as db:
  c=await seed_recovery(db,percentage='5')
  with pytest.raises(ValueError,match='ceiling'):await collect(db,c,'299.52')
  assert await db.scalar(select(func.count()).select_from(Event).where(Event.company_id==c.company.id))==0
  assert (await db.get(Result, (await db.scalar(select(Result.id).where(Result.payroll_calculation_id==c.replacement.id))))).net_amount==D('3080')

async def test_true_zero_cash_collection_has_actual_journal_and_no_fake_bank_payment(recovery_engine):
 async with AsyncSession(recovery_engine,expire_on_commit=False) as db:
  c=await seed_recovery(db,percentage='100',prior_cash='3080')
  before=await db.scalar(select(func.count()).select_from(Payment).where(Payment.company_id==c.company.id))
  event=await collect(db,c,'299.52',cash=False);await db.commit()
  assert event.disbursement_id is None and event.journal_entry_id is not None
  assert await db.scalar(select(func.count()).select_from(Payment).where(Payment.company_id==c.company.id))==before
  assert (await recovery_position(db,company_id=c.company.id,case_id=c.case.id,as_of=ON))[-1].fully_repaid_on==ON

async def test_positive_batch_and_pending_or_self_review_block_normal_settlement(recovery_engine):
 async with AsyncSession(recovery_engine,expire_on_commit=False) as db:
  c=await seed_recovery(db,review=False)
  with pytest.raises(ValueError):await review_recovery_case(db,company_id=c.company.id,case_id=c.case.id,data=RecoveryReviewCreate(review_reference='SYNTHETIC attempted self review'),actor_id=c.creator.id)
  with pytest.raises(Exception,match='recovery|Recovery'):await create_payroll_disbursement(db,company_id=c.company.id,payroll_calculation_id=c.replacement.id,bank_account_id=c.bank.id,payment_date=ON,created_by=c.creator.id,amount=D(1),request_key='SYNTHETIC-BYPASS')

async def test_violation_full_repayment_restores_next_month_and_old_proof_does_not_clear_new_violation(recovery_engine):
 async with AsyncSession(recovery_engine,expire_on_commit=False) as db:
  c=await seed_recovery(db,violation=True)
  event=await collect(db,c,'299.52','299.52');await db.commit()
  proof=await create_restoration_proof(db,company_id=c.company.id,case_id=c.case.id,data=RestorationCreate(employer_coverage_evidence_id=c.coverage.id,as_of=ON,request_key='SYNTHETIC-RESTORATION'),actor_id=c.reviewer.id)
  await db.commit();assert proof.eligible_from==date(2026,10,1)
  assert calculate(c,await load(db,c),month=date(2026,9,1)).applied==0
  assert calculate(c,await load(db,c,month=date(2026,10,1)),month=date(2026,10,1)).applied==D('1664')
  context=await load_approved_psp_claim_context(db,company_id=c.company.id,employee_id=c.employee.id,income_month=date(2026,10,1))
  assert context.proof['restoration']['id']==proof.id
  notice=await doc(db,c,issued=date(2026,10,2),received=date(2026,10,2),content=b'SYNTHETIC distinct later actual violation')
  app=await db.get(PayrollPSPDocument,c.claim.payload['data']['facts']['application_document_id'])
  events=deepcopy(c.claim.payload['data']['facts']['events'])+[dict(kind='verified_169_2_4_violation',occurred_on='2026-10-02',subject_key='employee',document_ids=[notice.id])]
  new=await register_claim(db,c,app,parent=c.claim.id,kind='violation_notice',received=date(2026,10,2),events=events);await approve(db,c,new,month=date(2026,10,1));await db.commit()
  assert calculate(c,await load(db,c,month=date(2026,10,1)),month=date(2026,10,1)).applied==0

async def test_missing_other_employer_proof_never_restores(recovery_engine):
 async with AsyncSession(recovery_engine,expire_on_commit=False) as db:
  c=await seed_recovery(db,violation=True,other_employer=True);await collect(db,c,'299.52','299.52');await db.commit()
  with pytest.raises(ValueError,match='employer|Employer'):await create_restoration_proof(db,company_id=c.company.id,case_id=c.case.id,data=RestorationCreate(employer_coverage_evidence_id=c.coverage.id,as_of=ON,request_key='SYNTHETIC-MISSING-OTHER'),actor_id=c.reviewer.id)
  assert await db.scalar(select(func.count()).select_from(Proof).where(Proof.company_id==c.company.id))==0

async def test_direct_sql_changed_hash_does_not_make_over_limit_collection_valid(recovery_engine):
 async with AsyncSession(recovery_engine,expire_on_commit=False) as db:
  c=await seed_recovery(db,percentage='5');event=await collect(db,c,'100');await db.commit()
  with pytest.raises(DBAPIError):
   async with db.begin_nested():
    await db.execute(text('UPDATE payroll_psp_recovery_events SET principal_amount=299.52 WHERE company_id=:co AND id=:id'),{'co':c.company.id,'id':event.id})
  with pytest.raises(DBAPIError):
   async with db.begin_nested():
    await db.execute(text('DELETE FROM payroll_psp_recovery_reviews WHERE company_id=:co'),{'co':c.company.id})
  assert (await recovery_position(db,company_id=c.company.id,case_id=c.case.id,as_of=ON))[-1].principal_outstanding==D('199.52')

async def test_genuine_reversal_reopens_both_debts_and_invalidates_restoration(recovery_engine):
 async with AsyncSession(recovery_engine,expire_on_commit=False) as db:
  c=await seed_recovery(db,violation=True);event=await collect(db,c,'299.52','299.52');await db.commit()
  await create_restoration_proof(db,company_id=c.company.id,case_id=c.case.id,data=RestorationCreate(employer_coverage_evidence_id=c.coverage.id,as_of=ON,request_key='SYNTHETIC-BEFORE-REVERSAL'),actor_id=c.reviewer.id);await db.commit()
  # Same open accounting day, explicitly distinct actual reversal document.
  ev=await evidence(db,c,'event_reversal',facts=dict(event_id=event.id,reversed_on=ON,original_source_sha256=event.source_sha256,actual_reversal_reference='SYNTHETIC actual reversal source reference'))
  await reverse_recovery_event(db,company_id=c.company.id,case_id=c.case.id,data=RecoveryReversalCreate(evidence_id=ev.id,request_key='SYNTHETIC-REVERSAL'),actor_id=c.reviewer.id);await db.commit()
  state=(await recovery_position(db,company_id=c.company.id,case_id=c.case.id,as_of=ON))[-1]
  assert state.principal_outstanding==state.penalty_outstanding==D('299.52') and state.fully_repaid_on is None
  with pytest.raises(ValueError):await load(db,c,month=date(2026,10,1))


async def test_actual_complete_other_employer_proof_restores_only_after_latest_payment(recovery_engine):
 async with AsyncSession(recovery_engine,expire_on_commit=False) as db:
  c=await seed_recovery(db,violation=True,other_employer=True);await collect(db,c,'299.52','299.52');await db.commit()
  other=await evidence(db,c,'employer_repayment',facts=dict(employer_key='UA:87654321',employee_identity_reference=c.employee.tax_number,violation_ids=c.violations,
   assessed_principal='100',assessed_penalty='100',repaid_principal='100',repaid_penalty='100',fully_repaid_on='2026-10-02',withdrawal_received_on=ON,
   source_operation_references=['SYNTHETIC genuine other-employer actual collection ledger']),issued=date(2026,10,3),received=date(2026,10,4))
  proof=await create_restoration_proof(db,company_id=c.company.id,case_id=c.case.id,data=RestorationCreate(employer_coverage_evidence_id=c.coverage.id,external_employer_evidence_ids=[other.id],as_of=date(2026,10,4),request_key='SYNTHETIC-OTHER-COMPLETE'),actor_id=c.reviewer.id)
  await db.commit();assert proof.fully_repaid_on==date(2026,10,2) and proof.eligible_from==date(2026,11,1)
  assert calculate(c,await load(db,c,month=date(2026,10,1)),month=date(2026,10,1)).applied==0
  assert calculate(c,await load(db,c,month=date(2026,11,1)),month=date(2026,11,1)).applied==D('1664')

async def test_annual_declaration_is_not_payment_and_personal_receipt_waits_for_typed_allocation(recovery_engine):
 from app.schemas.payroll_psp_recovery import RecoveryExternalEventCreate
 from app.services.payroll_psp_recovery_external import record_external_recovery_event
 async with AsyncSession(recovery_engine,expire_on_commit=False) as db:
  c=await seed_recovery(db,violation=True)
  on=date(2027,1,20)
  declaration=await evidence(db,c,'annual_declaration',facts=dict(case_id=c.case.id,tax_year=2026,principal='299.52',penalty='299.52',declaration_reference='SYNTHETIC actual accepted annual declaration',statement_received_on=on,termination_contract_id=None),issued=on,received=on)
  event=await record_external_recovery_event(db,company_id=c.company.id,case_id=c.case.id,data=RecoveryExternalEventCreate(evidence_id=declaration.id,request_key='SYNTHETIC-ANNUAL'),actor_id=c.reviewer.id);await db.commit()
  state=(await recovery_position(db,company_id=c.company.id,case_id=c.case.id,as_of=on))[-1]
  assert event.journal_entry_id is None and state.principal_outstanding==state.penalty_outstanding==D('299.52') and state.fully_repaid_on is None
  receipt=await evidence(db,c,'personal_repayment',facts=dict(case_id=c.case.id,principal='299.52',penalty='299.52',paid_on=on,accepted_annual_declaration_reference='SYNTHETIC actual annual source',actual_budget_payment_reference='SYNTHETIC actual taxpayer budget receipt'),issued=on,received=on)
  with pytest.raises(ValueError,match='allocation'):await record_external_recovery_event(db,company_id=c.company.id,case_id=c.case.id,data=RecoveryExternalEventCreate(evidence_id=receipt.id,request_key='SYNTHETIC-PERSONAL-PENDING'),actor_id=c.reviewer.id)
  assert await db.scalar(select(func.count()).select_from(Event).where(Event.company_id==c.company.id,Event.kind=='taxpayer_payment'))==0


async def test_failure_after_actual_collection_journal_rolls_back_whole_new_settlement(recovery_engine,monkeypatch):
 async with AsyncSession(recovery_engine,expire_on_commit=False) as db:
  c=await seed_recovery(db)
  before_journals=await db.scalar(select(func.count()).select_from(JournalEntry).where(JournalEntry.company_id==c.company.id))
  import app.services.payroll_disbursement_service as service
  async def fail(*args,**kwargs):raise ValueError('SYNTHETIC actual cash posting failure')
  monkeypatch.setattr(service,'generate_and_post_payroll_disbursement_journal',fail)
  with pytest.raises(ValueError,match='cash posting failure'):await collect(db,c,'299.52')
  assert await db.scalar(select(func.count()).select_from(Event).where(Event.company_id==c.company.id))==0
  assert await db.scalar(select(func.count()).select_from(JournalEntry).where(JournalEntry.company_id==c.company.id))==before_journals
  assert (await recovery_position(db,company_id=c.company.id,case_id=c.case.id,as_of=ON))[-1].principal_outstanding==D('299.52')

async def test_forged_new_event_cannot_reuse_old_available_income_snapshot(recovery_engine):
 async with AsyncSession(recovery_engine,expire_on_commit=False) as db:
  c=await seed_recovery(db,percentage='5');first=await collect(db,c,'100');await db.commit()
  source=deepcopy(first.source_snapshot);source['payload']['request_key']='SYNTHETIC-STALE-FORGED'
  # Hash recomputation cannot turn an already consumed historical capacity into
  # another real payment. The live SQL rejects missing actual prior membership.
  source['prior_events']=[{column.name:getattr(first,column.name) for column in first.__table__.columns}]
  from app.services.payroll_tax_policy_correction_source import canonical
  source=canonical(source)
  with pytest.raises(DBAPIError):
   async with db.begin_nested():
    row=Event(company_id=first.company_id,employee_id=first.employee_id,case_id=first.case_id,kind='withholding',occurred_on=ON,
     principal_amount=first.principal_amount,penalty_amount=first.penalty_amount,income_calculation_id=first.income_calculation_id,
     journal_entry_id=first.journal_entry_id,disbursement_id=first.disbursement_id,source_snapshot=source,source_sha256=source_hash(source),request_key='SYNTHETIC-STALE-FORGED',fingerprint=source_hash(source['payload']),created_by=c.reviewer.id)
    db.add(row);await db.flush();await db.execute(text('SET CONSTRAINTS ALL IMMEDIATE'))


async def test_already_paid_prior_income_recovery_uses_genuine_next_income_once(recovery_engine):
 from datetime import UTC,datetime
 from app.models.payroll import PayrollPeriod,PayrollInput,PayrollInputSalarySlice
 from app.models.employee_salary_rate import EmployeeSalaryRate
 from app.models.accounting_period import AccountingPeriod
 from app.services.payroll_calculation_service import calculate_payroll_input
 from app.services.payroll_accounting_service import generate_and_post_payroll_journal_entry
 from test_payroll_psp_monthly_postgresql import assess
 async with AsyncSession(recovery_engine,expire_on_commit=False) as db:
  c=await seed_recovery(db,prior_cash='3379.52')
  with pytest.raises(ValueError):await collect(db,c,'299.52')
  period=PayrollPeriod(company_id=c.company.id,year=2026,month=10,start_date=date(2026,10,1),end_date=date(2026,10,31),status='draft',created_by=c.creator.id)
  db.add(period);await db.flush()
  inp=PayrollInput(company_id=c.company.id,payroll_period_id=period.id,employment_contract_id=c.contract.id,monthly_norm_minutes=10560,scheduled_minutes=1920,worked_minutes=1920,created_by=c.creator.id)
  db.add(inp);await db.flush()
  rate=await db.scalar(select(EmployeeSalaryRate).where(EmployeeSalaryRate.company_id==c.company.id,EmployeeSalaryRate.employment_contract_id==c.contract.id))
  db.add(PayrollInputSalarySlice(company_id=c.company.id,payroll_input_id=inp.id,salary_rate_id=rate.id,salary_rate_type='monthly',salary_rate_amount=rate.amount,currency_code='UAH',effective_from=period.start_date,effective_to=period.end_date,scheduled_minutes=1920,worked_minutes=1920))
  await db.flush();period.status='finalized';period.finalized_by=c.creator.id;period.finalized_at=datetime.now(UTC);await db.flush()
  calc=await calculate_payroll_input(db,company_id=c.company.id,payroll_input_id=inp.id,calculated_by=c.creator.id,minimum_wage_context={'full_time_norm_minutes':10560,'norm_reference':'SYNTHETIC genuine reviewed October calendar'})
  result=await assess(db,c,calc);assert result.net_amount==D('3080')
  db.add(AccountingPeriod(company_id=c.company.id,year=2026,month=10,start_date=period.start_date,end_date=period.end_date,status='open',is_locked=False));await db.flush()
  await generate_and_post_payroll_journal_entry(db,company_id=c.company.id,payroll_calculation_id=calc.id,created_by=c.creator.id,posting_date=period.end_date);await db.commit()
  event=await collect_recovery_from_salary(db,company_id=c.company.id,case_id=c.case.id,data=RecoveryCollectionCreate(income_calculation_id=calc.id,collection_date=period.end_date,principal='299.52',penalty='0',authority_evidence_id=c.authority.id,bank_account_id=c.bank.id,request_key='SYNTHETIC-NEXT-INCOME'),actor_id=c.reviewer.id);await db.commit()
  assert (await db.get(Payment,event.disbursement_id)).amount==D('2780.48')
  assert (await recovery_position(db,company_id=c.company.id,case_id=c.case.id,as_of=period.end_date))[-1].principal_outstanding==0
  balance=await employee_payroll_balance(db,company_id=c.company.id,employee_id=c.employee.id,as_of=period.end_date)
  assert balance['complete'] and balance['balances'][0]['balance']==0
