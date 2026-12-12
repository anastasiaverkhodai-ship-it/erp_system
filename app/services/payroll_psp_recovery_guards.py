"""Mandatory settlement gates for positive PSP underpayment and native recovery."""
from decimal import Decimal as D
from sqlalchemy import select
from app.models.employment_contract import EmploymentContract
from app.models.payroll_psp_recovery import PayrollPSPRecoveryCase as Case,PayrollPSPRecoveryReview as Review,PayrollPSPRecoveryEvent as Event
from app.models.payroll_tax_policy_correction import PayrollTaxPolicyCorrectionRequest as Request,PayrollTaxPolicyCorrectionReview as TaxReview
from app.models.payroll_sick_correction_application import PayrollSickPayrollRevision as Revision
from app.models.journal_entry import JournalEntry
from app.services.payroll_psp_recovery_plan import RecoveryError as Error,RecoveryEvent,AssessedDebt,RecoveryKind,position


async def require_recovery_settlement(db,*,company_id,employee_id,payment_date,error_type,disbursement_id=None,advance_id=None):
 from app.services.payroll_psp_recovery_collection import preparing
 reviewed=list((await db.execute(select(Case,Review).outerjoin(Review,(Review.company_id==Case.company_id)&(Review.case_id==Case.id)).where(Case.company_id==company_id,Case.employee_id==employee_id))).all())
 applications=(await db.execute(select(Request,TaxReview).join(TaxReview,(TaxReview.company_id==Request.company_id)&(TaxReview.request_id==Request.id)).where(Request.company_id==company_id,Request.employee_id==employee_id))).all()
 positive_batches={}
 for request,taxreview in applications:
  if not request.payload.get('recalculation_basis') or request.payload['correction_date']>payment_date.isoformat():continue
  rows=list((await db.scalars(select(Revision).where(Revision.company_id==company_id,Revision.application_id==taxreview.application_id))).all())
  key=request.payload['recalculation_basis']['command']['request_key']
  record=positive_batches.setdefault(key,{'ids':set(),'principal':D(0)})
  record['ids'].update(r.id for r in rows)
  record['principal']+=sum((D(r.replacement_financial['personal_income_tax'])-D(r.original_financial['personal_income_tax']) for r in rows),D(0))
 from app.services.payroll_employment_recovery import employment_batches
 positive_batches.update(await employment_batches(db, company_id=company_id, employee_id=employee_id, as_of=payment_date))
 for batch in positive_batches.values():
  if batch['principal']<=0:continue
  matching=[(c,r) for c,r in reviewed if {x['id'] for m in c.source_snapshot['members'] for x in m['revisions']}==batch['ids']]
  if len(matching)!=1 or matching[0][1] is None:raise error_type('Positive PSP recalculation requires complete actual recovery context and independent accounting review before settlement')
 for case,review in reviewed:
  if case.assessed_on>payment_date:continue
  if review is None:raise error_type('Pending PSP recovery assessment blocks settlement until reviewed')
  journal=await db.scalar(select(JournalEntry).where(JournalEntry.company_id==company_id,JournalEntry.id==review.recognition_journal_id))
  if journal is None or journal.status!='posted' or journal.entry_date>payment_date:raise error_type('PSP recovery recognition is not active')
  rows=list((await db.scalars(select(Event).where(Event.company_id==company_id,Event.case_id==case.id))).all())
  debt=AssessedDebt(RecoveryKind(case.kind),case.principal_amount,case.penalty_amount,tuple(x['id'] for m in case.source_snapshot['members'] for x in m['revisions']),case.assessed_on,tuple(case.source_snapshot['violation_ids']))
  state=position(debt,tuple(RecoveryEvent(e.id,e.kind,e.occurred_on,e.principal_amount,e.penalty_amount,e.source_sha256,e.reverses_id) for e in rows),as_of=payment_date)
  linked=next((e for e in rows if e.kind=='withholding' and e.disbursement_id==disbursement_id and e.occurred_on==payment_date and e.id in state.active_event_ids),None) if disbursement_id else None
  if linked is not None:continue
  if state.principal_outstanding or state.penalty_outstanding:
   if preparing(db) and disbursement_id is None and advance_id is None:continue
   raise error_type('Outstanding PSP recovery requires actual coordinated withholding; advance/ordinary payout cannot bypass the reviewed limit')


async def recovery_balance_adjustment(db,*,company_id,employee_id,as_of):
 rows=(await db.execute(select(Case,Review,JournalEntry).join(Review,(Review.company_id==Case.company_id)&(Review.case_id==Case.id)).join(JournalEntry,(JournalEntry.company_id==Case.company_id)&(JournalEntry.id==Review.recognition_journal_id)).where(Case.company_id==company_id,Case.employee_id==employee_id,JournalEntry.entry_date<=as_of))).all()
 restored=D(0);collected=D(0);issues=[];cases=[]
 for case,review,journal in rows:
  if journal.status!='posted':issues.append('psp_recovery_recognition_not_active');continue
  restored+=case.principal_amount
  events=list((await db.scalars(select(Event).where(Event.company_id==company_id,Event.case_id==case.id))).all())
  active=[e for e in events if e.kind=='withholding' and e.occurred_on<=as_of and not any(r.kind=='reversal' and r.reverses_id==e.id and r.occurred_on<=as_of for r in events)]
  for e in active:
   posting=await db.scalar(select(JournalEntry).where(JournalEntry.company_id==company_id,JournalEntry.id==e.journal_entry_id))
   if posting is None or posting.status not in ('posted','reversed') or posting.entry_date>as_of:issues.append('psp_recovery_collection_not_recognized')
   collected+=e.principal_amount+e.penalty_amount
  cases.append(case.id)
 return {'principal_reclassified':restored,'actual_collection':collected,'net_adjustment':restored-collected,'case_ids':cases,'issues':issues}
