"""A genuine independently verified reversal reopens the debt and its provenance."""
from sqlalchemy import select
from app.models.payroll_psp_recovery import PayrollPSPRecoveryEvent as Event
from app.services.payroll_psp_recovery_source import verified_evidence
from app.services.payroll_psp_recovery_service import recovery_position,case_record
from app.services.payroll_psp_recovery_plan import RecoveryError as Error,RecoveryEvent,position
from app.services.payroll_tax_policy_correction_source import snapshot_row,source_hash,canonical
from app.services.payroll_mutation_guard import serialized_payroll_mutation

@serialized_payroll_mutation(Error)
async def reverse_recovery_event(db,*,company_id,case_id,data,actor_id):
 payload={'case_id':case_id,**data.model_dump(mode='json')};fingerprint=source_hash(payload)
 old=await db.scalar(select(Event).where(Event.company_id==company_id,Event.request_key==data.request_key))
 if old:
  if old.case_id!=case_id or old.fingerprint!=fingerprint:raise Error('Reversal request conflict')
  return old
 case=await case_record(db,company_id=company_id,case_id=case_id)
 evidence,facts,document=await verified_evidence(db,company_id=company_id,employee_id=case.employee_id,evidence_id=data.evidence_id,kind='event_reversal')
 original=await db.scalar(select(Event).where(Event.company_id==company_id,Event.case_id==case_id,Event.id==facts.event_id))
 if original is None or original.kind=='reversal' or original.source_sha256!=facts.original_source_sha256:raise Error('Exact actual original recovery event required')
 if facts.reversed_on<original.occurred_on or facts.reversed_on>document.issued_on:raise Error('Reversal must be supported by actual document chronology')
 case,review,debt,events,state=await recovery_position(db,company_id=company_id,case_id=case_id,as_of=facts.reversed_on)
 if any(e.occurred_on>facts.reversed_on for e in events) or original.id not in state.active_event_ids:raise Error('Cannot reverse inactive event or erase later recovery chronology')
 body=canonical({'schema':'psp-recovery-reversal-v1','case':snapshot_row(case),'review':snapshot_row(review),
  'original':snapshot_row(original),'prior_events':[snapshot_row(e) for e in events],'evidence':snapshot_row(evidence),'payload':payload})
 candidate=RecoveryEvent(max((x.id for x in events),default=0)+1,'reversal',facts.reversed_on,original.principal_amount,original.penalty_amount,source_hash(body),original.id)
 position(debt,tuple(RecoveryEvent(e.id,e.kind,e.occurred_on,e.principal_amount,e.penalty_amount,e.source_sha256,e.reverses_id) for e in events)+(candidate,),as_of=facts.reversed_on)
 async with db.begin_nested():
  journal=None
  if original.disbursement_id is not None:
   from app.services.payroll_disbursement_service import reverse_payroll_disbursement_journal
   await reverse_payroll_disbursement_journal(db,company_id=company_id,payroll_disbursement_id=original.disbursement_id,reversal_date=facts.reversed_on,reversed_by=actor_id)
  if original.journal_entry_id is not None:
   from app.services.accounting_reversal import reverse_journal_entry
   journal=await reverse_journal_entry(db,company_id,original.journal_entry_id,facts.reversed_on,actor_id)
  row=Event(company_id=company_id,employee_id=case.employee_id,case_id=case_id,kind='reversal',occurred_on=facts.reversed_on,
   principal_amount=original.principal_amount,penalty_amount=original.penalty_amount,evidence_id=evidence.id,reverses_id=original.id,
   journal_entry_id=journal.id if journal else None,source_snapshot=body,source_sha256=source_hash(body),request_key=data.request_key,fingerprint=fingerprint,created_by=actor_id)
  db.add(row);await db.flush();return row
