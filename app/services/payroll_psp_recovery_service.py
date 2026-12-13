"""Native PSP recovery workflow; caller owns commit, immutable SQL guards required."""
from datetime import date
from decimal import Decimal as D
from sqlalchemy import select
from sqlalchemy.orm import selectinload
from app.models.payroll_psp_recovery import PayrollPSPRecoveryCase as Case,PayrollPSPRecoveryReview as Review,PayrollPSPRecoveryEvidence as Evidence,PayrollPSPRecoveryEvent as Event,PayrollPSPRestorationProof as Restoration
from app.models.account import Account
from app.models.journal_entry import JournalEntry,JournalEntryStatus
from app.models.journal_entry_line import JournalEntryLine
from app.schemas.payroll_psp_recovery import RecoveryCaseCreate
from app.schemas.payroll_employment_expansion import EmploymentRecoveryCaseCreate
from app.services.payroll_psp_recovery_source import document_covers,document_source,verified_evidence,capture_case
from app.services.payroll_psp_recovery_plan import RecoveryError as Error,RecoveryKind,AssessedDebt,RecoveryEvent,position
from app.services.payroll_tax_policy_correction_source import snapshot_row,source_hash,canonical
from app.services.payroll_mutation_guard import serialized_payroll_mutation
from app.services.accounting_account_roles import AccountingAccountRole as Role
from app.services.accounting_account_role_resolver import resolve_company_account_roles
from app.services.accounting_period_service import ensure_period_open


async def case_record(db,*,company_id,case_id):
 row=await db.scalar(select(Case).where(Case.company_id==company_id,Case.id==case_id).execution_options(populate_existing=True))
 if row is None:raise Error('Recovery case not found in company')
 return row


@serialized_payroll_mutation(Error)
async def register_recovery_evidence(db,*,company_id,employee_id,data,actor_id):
 payload=data.model_dump(mode='json');fingerprint=source_hash(payload)
 old=await db.scalar(select(Evidence).where(Evidence.company_id==company_id,Evidence.request_key==data.request_key))
 if old:
  if old.employee_id!=employee_id or old.fingerprint!=fingerprint or old.verified_by!=actor_id:raise Error('Recovery evidence request conflict')
  await verified_evidence(db,company_id=company_id,employee_id=employee_id,evidence_id=old.id)
  return old
 doc,body=await document_source(db,company_id=company_id,employee_id=employee_id,document_id=data.document_id,kind=data.facts.kind)
 if doc.created_by==actor_id:raise Error('Actual recovery document requires independent verification')
 facts=data.facts
 source_date=getattr(facts,'fully_repaid_on',None) or getattr(facts,'paid_on',None) or getattr(facts,'withholding_date',None)
 if source_date and source_date>doc.issued_on:raise Error('Document cannot prove a later financial event')
 if facts.kind=='collection_authority' and facts.allocation is not None:
  from app.models.payroll import PayrollCalculation
  from app.models.employment_contract import EmploymentContract
  split=facts.allocation
  case=await case_record(db,company_id=company_id,case_id=split.case_id)
  if (case.employee_id!=employee_id or case.kind!='pcu_169_4_4'
     or split.collection_date<case.assessed_on or not document_covers(doc, split.collection_date)):
   raise Error('Reviewed allocation date or owner does not match the ordinary debt')
  if not await db.scalar(select(PayrollCalculation.id).join(EmploymentContract,
       (EmploymentContract.id==PayrollCalculation.employment_contract_id)&(EmploymentContract.company_id==PayrollCalculation.company_id))
       .where(PayrollCalculation.company_id==company_id, PayrollCalculation.id==split.income_calculation_id,
              EmploymentContract.employee_id==employee_id)):
   raise Error('Reviewed allocation must identify this employee income')
 if facts.kind=='employer_coverage':
  if doc.valid_from!=facts.violation_month:raise Error('Employer scope document must explicitly identify violation month')
 if facts.kind=='employer_repayment' and facts.fully_repaid_on is not None and facts.fully_repaid_on<facts.withdrawal_received_on:raise Error('Repayment chronology differs from actual withdrawal')
 row=Evidence(company_id=company_id,employee_id=employee_id,document_id=doc.id,kind=facts.kind,facts=payload['facts'],source_snapshot=body,source_sha256=source_hash(body),
  verification_reference=data.verification_reference,request_key=data.request_key,fingerprint=fingerprint,verified_by=actor_id)
 db.add(row);await db.flush();return row


@serialized_payroll_mutation(Error)
async def request_recovery_case(db,*,company_id,data,actor_id):
 payload=data.model_dump(mode='json');fingerprint=source_hash(payload)
 old=await db.scalar(select(Case).where(Case.company_id==company_id,Case.request_key==data.request_key))
 if old:
  if old.fingerprint!=fingerprint:raise Error('Recovery case request contains different facts')
  return old
 debt,source,authority=await capture_case(db,company_id=company_id,data=data)
 # This query is reinforced by a deferred SQL membership guard; a source
 # correction cannot finance several independent recovery cases.
 existing=list((await db.scalars(select(Case).where(Case.company_id==company_id,Case.employee_id==data.employee_id))).all())
 ids={f['id'] for m in source['members'] for f in m['revisions']}
 if any(ids & {f['id'] for m in x.source_snapshot['members'] for f in m['revisions']} for x in existing):raise Error('Native correction already belongs to a recovery case')
 row=Case(company_id=company_id,employee_id=data.employee_id,kind=data.kind,assessed_on=debt.assessed_on,principal_amount=debt.principal,penalty_amount=debt.penalty,
  payload=payload,source_snapshot=source,source_sha256=source_hash(source),request_key=data.request_key,fingerprint=fingerprint,created_by=actor_id)
 db.add(row);await db.flush();return row


def _stored_command(payload):
 model = EmploymentRecoveryCaseCreate if payload.get('source_kind') == 'employment_expansion' else RecoveryCaseCreate
 return model.model_validate(payload)


async def _reviewed_case(db,*,company_id,case_id):
 case=await case_record(db,company_id=company_id,case_id=case_id)
 review=await db.scalar(select(Review).where(Review.company_id==company_id,Review.case_id==case.id))
 if review is None or review.reviewed_by==case.created_by or review.reviewed_fingerprint!=case.fingerprint or review.reviewed_source_sha256!=case.source_sha256:raise Error('Exact independent native recovery review required')
 debt,source,authority=await capture_case(db,company_id=company_id,data=_stored_command(case.payload),frozen_claim_context=case.source_snapshot['claim_context'])
 if source!=case.source_snapshot or source_hash(source)!=case.source_sha256 or (debt.principal,debt.penalty)!=(case.principal_amount,case.penalty_amount):raise Error('Recovery financial/documentary source changed')
 journal=await db.scalar(select(JournalEntry).where(JournalEntry.company_id==company_id,JournalEntry.id==review.recognition_journal_id))
 if journal is None or journal.status!='posted' or journal.reversal_of_id is not None:raise Error('Actual reviewed debt reclassification is missing or reversed')
 return case,review,debt,authority


@serialized_payroll_mutation(Error)
async def review_recovery_case(db,*,company_id,case_id,data,actor_id):
 case=await case_record(db,company_id=company_id,case_id=case_id)
 old=await db.scalar(select(Review).where(Review.company_id==company_id,Review.case_id==case.id))
 if old:
  if old.reviewed_by!=actor_id or old.review_reference!=data.review_reference:raise Error('Recovery independent review cannot be reassigned')
  await _reviewed_case(db,company_id=company_id,case_id=case.id);return old
 if actor_id==case.created_by:raise Error('Independent recovery reviewer required')
 debt,source,authority=await capture_case(db,company_id=company_id,data=_stored_command(case.payload))
 if source!=case.source_snapshot or source_hash(source)!=case.source_sha256:raise Error('Sources changed before recovery review')
 async with db.begin_nested():
  receivable=await db.scalar(select(Account).where(Account.company_id==company_id,Account.id==authority.employee_receivable_account_id))
  if receivable is None or not receivable.is_active or not receivable.is_postable or str(receivable.account_type) not in ('asset','AccountType.ASSET'):raise Error('Documented active employee receivable account required')
  penalty=None
  if debt.penalty:
   if authority.penalty_liability_account_id is None:raise Error('Actual independently documented penalty liability account required')
   penalty=await db.scalar(select(Account).where(Account.company_id==company_id,Account.id==authority.penalty_liability_account_id))
   if penalty is None or not penalty.is_active or not penalty.is_postable or str(penalty.account_type) not in ('liability','AccountType.LIABILITY'):raise Error('Applicable active penalty liability account required')
  roles=await resolve_company_account_roles(db,company_id=company_id,roles=(Role.PAYROLL_NET_PAYABLE,))
  net=roles[Role.PAYROLL_NET_PAYABLE]
  if len({net.id,receivable.id,*([penalty.id] if penalty else [])})!=(3 if penalty else 2):raise Error('Recovery accounts must represent distinct liabilities and receivable')
  await ensure_period_open(company_id,case.assessed_on,db)
  journal=JournalEntry(company_id=company_id,entry_date=case.assessed_on,status=JournalEntryStatus.DRAFT,created_by=actor_id,
   description=f'Reviewed PSP recovery case {case.id}: reclassify uncollected principal; recognize documented penalty')
  journal.lines=[JournalEntryLine(line_no=1,account_id=receivable.id,debit=debt.principal+debt.penalty,credit=D(0),description='Documented employee recovery receivable'),
                 JournalEntryLine(line_no=2,account_id=net.id,debit=D(0),credit=debt.principal,description='Restore uncollected principal to net payable; PIT already recognized')]
  if penalty:
   journal.lines.append(JournalEntryLine(line_no=3,account_id=penalty.id,debit=D(0),credit=debt.penalty,description='Documented PSP violation penalty liability'))
  db.add(journal);await db.flush()
  review=Review(company_id=company_id,case_id=case.id,reviewed_fingerprint=case.fingerprint,reviewed_source_sha256=case.source_sha256,
   recognition_journal_id=journal.id,employee_receivable_account_id=receivable.id,penalty_liability_account_id=penalty.id if penalty else None,review_reference=data.review_reference,reviewed_by=actor_id)
  db.add(review);await db.flush()
  from app.services.accounting_posting import post_journal_entry
  await post_journal_entry(db,company_id,journal.id)

 return review


async def recovery_position(db,*,company_id,case_id,as_of):
 case,review,debt,authority=await _reviewed_case(db,company_id=company_id,case_id=case_id)
 rows=list((await db.scalars(select(Event).where(Event.company_id==company_id,Event.case_id==case.id).order_by(Event.occurred_on,Event.id))).all())
 events=tuple(RecoveryEvent(e.id,e.kind,e.occurred_on,e.principal_amount,e.penalty_amount,e.source_sha256,e.reverses_id) for e in rows)
 await _verify_recovery_postings(db,company_id=company_id,rows=rows,as_of=as_of)
 return case,review,debt,rows,position(debt,events,as_of=as_of)


async def _verify_recovery_postings(db, *, company_id, rows, as_of):
 """Read the recorded legs directly, without refreshing or replacing pending ORM changes."""
 from app.models.payroll_disbursement import PayrollDisbursement
 reversed_ids = {row.reverses_id for row in rows if row.kind == 'reversal' and row.occurred_on <= as_of}
 disclosures = {row.id for row in rows if row.kind == 'annual_transfer'}
 for row in rows:
  if source_hash(row.source_snapshot) != row.source_sha256:
   raise Error('Recovery event source hash mismatch')
  if row.kind == 'annual_transfer' or (row.kind == 'reversal' and row.reverses_id in disclosures):
   if row.journal_entry_id is not None or row.disbursement_id is not None:
    raise Error('Annual disclosure and reversal cannot create a journal or settlement')
   continue
  journal = (await db.execute(select(JournalEntry.status, JournalEntry.entry_date).where(
   JournalEntry.company_id == company_id, JournalEntry.id == row.journal_entry_id))).one_or_none()
  if journal is None or journal.status not in ('posted','reversed') or journal.entry_date != row.occurred_on:
   raise Error('Actual recovery financial journal required')
  if (journal.status == 'reversed' and row.kind != 'reversal'
      and row.occurred_on <= as_of and row.id not in reversed_ids):
   reversal = (await db.execute(select(JournalEntry.entry_date).where(
    JournalEntry.company_id == company_id, JournalEntry.reversal_of_id == row.journal_entry_id,
    JournalEntry.status == 'posted'))).one_or_none()
   if reversal is None or reversal.entry_date <= as_of:
    raise Error('Financial reversal requires corresponding recovery ledger reversal')
  if row.disbursement_id is not None:
   payment = (await db.execute(select(PayrollDisbursement.confirmed_at, PayrollDisbursement.reversed_on).where(
    PayrollDisbursement.company_id == company_id,
    PayrollDisbursement.id == row.disbursement_id))).one_or_none()
   if payment is None or payment.confirmed_at is None:
    raise Error('Recovery collection has no real confirmed payroll settlement')
   if payment.reversed_on and payment.reversed_on <= as_of and row.id not in reversed_ids:
    raise Error('Payment reversal requires corresponding recovery reversal')


async def require_separate_deduction_payment(db, *, company_id, employee_id, payment_date,
                                            disbursement_id=None):
 """Reconcile earlier recoveries before a separate enforcement payment posts.

 The regular settlement guard checks the outstanding amount. A zero balance in
 that event stream alone does not establish that the collection and its payout
 are still posted. A payment must also never belong to both workflows.
 """
 rows = (await db.execute(select(
  Event.id, Event.kind, Event.occurred_on, Event.reverses_id, Event.journal_entry_id,
  Event.disbursement_id, Event.source_snapshot, Event.source_sha256,
 ).where(Event.company_id == company_id, Event.employee_id == employee_id,
         Event.occurred_on <= payment_date).order_by(Event.occurred_on, Event.id))).all()
 if disbursement_id is not None and any(row.disbursement_id == disbursement_id for row in rows):
  raise Error('The same payment cannot fund PSP recovery and an enforcement deduction')
 await _verify_recovery_postings(db, company_id=company_id, rows=rows, as_of=payment_date)
