"""Document-backed annual disclosure and actual personal payment, not synthetic cash."""
from datetime import date
from decimal import Decimal as D
from sqlalchemy import select
from app.models.payroll_psp_recovery import PayrollPSPRecoveryEvent as Event
from app.models.employment_contract import EmploymentContract
from app.services.payroll_psp_recovery_service import recovery_position
from app.services.payroll_psp_recovery_source import verified_evidence
from app.services.payroll_psp_recovery_plan import RecoveryError as Error, RecoveryEvent, position
from app.services.payroll_tax_policy_correction_source import source_hash, snapshot_row, canonical
from app.services.payroll_mutation_guard import serialized_payroll_mutation


@serialized_payroll_mutation(Error)
async def record_external_recovery_event(db, *, company_id, case_id, data, actor_id):
 payload={'case_id':case_id,**data.model_dump(mode='json')};fingerprint=source_hash(payload)
 old=await db.scalar(select(Event).where(Event.company_id==company_id,Event.request_key==data.request_key))
 if old:
  if old.case_id!=case_id or old.fingerprint!=fingerprint:raise Error('External recovery event request conflict')
  return old
 from app.services.payroll_psp_recovery_service import case_record
 case=await case_record(db,company_id=company_id,case_id=case_id)
 evidence,facts,document=await verified_evidence(db,company_id=company_id,employee_id=case.employee_id,evidence_id=data.evidence_id)
 if facts.kind not in {'personal_repayment','annual_declaration'} or facts.case_id!=case.id:raise Error('Actual employee declaration/payment proof must identify exact recovery case')
 if facts.kind=='personal_repayment':
  raise Error('Actual personal budget receipt retained; application requires coordinated native PIT remittance allocation to prevent duplicate liability settlement')
 else:
  kind='annual_transfer';occurred=facts.statement_received_on
  if facts.tax_year!=case.assessed_on.year:raise Error('Annual declaration year differs from assessed obligation')
  # The ordinary recalculation branch transfers only a genuine final-employment
  # shortfall. Merely choosing an annual declaration does not end withholding.
  if case.kind=='pcu_169_4_4':
   contract=await db.scalar(select(EmploymentContract).where(EmploymentContract.company_id==company_id,EmploymentContract.employee_id==case.employee_id,EmploymentContract.id==facts.termination_contract_id))
   if contract is None or contract.end_date is None or not case.assessed_on<=contract.end_date<=occurred:
    raise Error('169.4.4 annual transfer requires actual final-employment settlement')
  elif facts.termination_contract_id is not None:
   raise Error('Violation declaration must not invent an unrelated termination')
 if occurred>document.received_on or document.issued_on>document.received_on:raise Error('External proof cannot establish future payment/receipt')
 case,review,debt,events,current=await recovery_position(db,company_id=company_id,case_id=case_id,as_of=occurred)
 if any(e.occurred_on>occurred for e in events):raise Error('Cannot insert financial event behind already recorded recovery chronology')
 if facts.principal+facts.penalty<=0:raise Error('Actual nonempty obligation/payment required')
 if kind=='taxpayer_payment':
  # A budget receipt alone must also identify the taxpayer's accepted annual
  # liability: no fictitious transfer or reclassification of employer remittance.
  if facts.principal>current.annual_transfer_principal or facts.penalty>current.annual_transfer_penalty:
   raise Error('Actual personal payment exceeds evidenced annual employee liability')
  paid_p=sum((e.principal_amount for e in events if e.id in current.active_event_ids and e.kind=='taxpayer_payment'),D(0))
  paid_f=sum((e.penalty_amount for e in events if e.id in current.active_event_ids and e.kind=='taxpayer_payment'),D(0))
  if paid_p+facts.principal>current.annual_transfer_principal or paid_f+facts.penalty>current.annual_transfer_penalty:
   raise Error('Personal budget receipt cannot repay an annual obligation twice')
 body=canonical({'schema':'psp-recovery-external-event-v1','case':snapshot_row(case),'review':snapshot_row(review),
  'prior_events':[snapshot_row(e) for e in events], 'evidence':snapshot_row(evidence),'document':evidence.source_snapshot,'payload':payload})
 hypothetical=RecoveryEvent(max((x.id for x in events),default=0)+1,kind,occurred,facts.principal,facts.penalty,source_hash(body))
 position(debt,tuple(RecoveryEvent(e.id,e.kind,e.occurred_on,e.principal_amount,e.penalty_amount,e.source_sha256,e.reverses_id) for e in events)+(hypothetical,),as_of=occurred)
 async with db.begin_nested():
  journal=None
  if kind=='taxpayer_payment':
   from app.models.journal_entry import JournalEntry
   from app.models.journal_entry_line import JournalEntryLine
   from app.services.accounting_account_roles import AccountingAccountRole as Role
   from app.services.accounting_account_role_resolver import resolve_company_account_roles
   from app.services.accounting_period_service import ensure_period_open
   await ensure_period_open(company_id,occurred,db)
   accounts=await resolve_company_account_roles(db,company_id=company_id,roles=(Role.PAYROLL_PIT_PAYABLE,))
   journal=JournalEntry(company_id=company_id,entry_date=occurred,status='draft',created_by=actor_id,
    description=f'Documented actual personal budget payment for PSP recovery {case.id}')
   journal.lines=[]
   if facts.principal:
    journal.lines.append(JournalEntryLine(line_no=len(journal.lines)+1,account_id=accounts[Role.PAYROLL_PIT_PAYABLE].id,debit=facts.principal,credit=D(0),description='Actual documented principal paid directly to budget'))
   if facts.penalty:
    if review.penalty_liability_account_id is None:raise Error('Actual documented penalty account required')
    journal.lines.append(JournalEntryLine(line_no=len(journal.lines)+1,account_id=review.penalty_liability_account_id,debit=facts.penalty,credit=D(0),description='Actual documented penalty paid directly to budget'))
   journal.lines.append(JournalEntryLine(line_no=len(journal.lines)+1,account_id=review.employee_receivable_account_id,debit=D(0),credit=facts.principal+facts.penalty,description='Extinguish receivable from actual budget receipt; no fabricated bank movement'))
   db.add(journal);await db.flush()
  row=Event(company_id=company_id,employee_id=case.employee_id,case_id=case.id,kind=kind,occurred_on=occurred,
   principal_amount=facts.principal,penalty_amount=facts.penalty,evidence_id=evidence.id,journal_entry_id=journal.id if journal else None,
   source_snapshot=body,source_sha256=source_hash(body),request_key=data.request_key,fingerprint=fingerprint,created_by=actor_id)
  db.add(row);await db.flush()
  if journal:
   from app.services.accounting_posting import post_journal_entry
   await post_journal_entry(db,company_id,journal.id)
 return row
