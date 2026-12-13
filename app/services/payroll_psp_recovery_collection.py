"""Actual salary recovery against an independently documented legal ceiling.

The principal is reclassified once by case review, then collected once. No new
PIT accrual and no zero-amount bank transfer are manufactured by this module.
"""
from contextlib import contextmanager
from dataclasses import asdict
from decimal import Decimal as D, ROUND_DOWN
from sqlalchemy import select
from sqlalchemy.orm import selectinload
from app.models.payroll import PayrollCalculation as Calculation,PayrollCalculationLine as Earning
from app.models.employment_contract import EmploymentContract
from app.models.payroll_statutory import PayrollStatutoryResult as Result,PayrollStatutoryResultLine as TaxLine
from app.models.payroll_disbursement import PayrollDisbursement as Payment
from app.models.payroll_advance import PayrollAdvance as Advance
from app.models.journal_entry import JournalEntry
from app.models.journal_entry_line import JournalEntryLine
from app.models.payroll_psp_recovery import PayrollPSPRecoveryCase as Case,PayrollPSPRecoveryReview as Review,PayrollPSPRecoveryEvent as Event
from app.services.payroll_psp_recovery_plan import RecoveryError as Error, VerifiedIncomeCapacity,plan_collection
from app.services.payroll_psp_recovery_service import recovery_position
from app.services.payroll_psp_recovery_source import document_covers,verified_evidence,recovery_calculation_snapshot
from app.services.payroll_tax_policy_correction_source import snapshot_row,source_hash,canonical
from app.services.payroll_revision_service import require_current_calculation
from app.services.payroll_sick_financial_sources import sick_settlement_chain,recognized_sick_chain
from app.services.payroll_mutation_guard import serialized_payroll_mutation
from app.services.accounting_account_roles import AccountingAccountRole as Role
from app.services.accounting_account_role_resolver import resolve_company_account_roles
from app.services.accounting_period_service import ensure_period_open

_PREPARING=object()

@contextmanager
def _prepare(db):
 previous=db.info.get('psp_recovery_collection_prepare');db.info['psp_recovery_collection_prepare']=_PREPARING
 try:yield
 finally:
  if previous is None:db.info.pop('psp_recovery_collection_prepare',None)
  else:db.info['psp_recovery_collection_prepare']=previous


def preparing(db):return db.info.get('psp_recovery_collection_prepare') is _PREPARING


async def active_income_events(db,*,company_id,calculation_ids,as_of,strict_chronology=True):
 rows=list((await db.scalars(select(Event).where(Event.company_id==company_id,Event.income_calculation_id.in_(calculation_ids)).order_by(Event.id))).all())
 reversals=list((await db.scalars(select(Event).where(Event.company_id==company_id,Event.reverses_id.in_([r.id for r in rows] or [-1])))).all())
 if strict_chronology and any(r.occurred_on>as_of for r in rows+reversals):raise Error('Payroll settlement cannot predate already recorded recovery chronology')
 return [r for r in rows if r.occurred_on<=as_of and not any(x.reverses_id==r.id and x.occurred_on<=as_of for x in reversals)],rows+reversals


async def recognition_adjustments(db,*,company_id,calculation_ids,as_of):
 """Signed per-source allocation; aggregate equals reviewed batch principal."""
 joined=(await db.execute(select(Case,Review).join(Review,(Review.company_id==Case.company_id)&(Review.case_id==Case.id)).where(Case.company_id==company_id))).all()
 amount=D(0);proof=[]
 for case,review in joined:
  if case.assessed_on>as_of:continue
  revisions=[r for m in case.source_snapshot['members'] for r in m['revisions'] if r['replacement_calculation_id'] in calculation_ids]
  if not revisions:continue
  journal=await db.scalar(select(JournalEntry).where(JournalEntry.company_id==company_id,JournalEntry.id==review.recognition_journal_id))
  if journal is None or journal.status!='posted' or journal.entry_date>as_of:raise Error('Recovery recognition must be active before employee settlement')
  allocated=sum((D(r['replacement_financial']['personal_income_tax'])-D(r['original_financial']['personal_income_tax']) for r in revisions),D(0))
  amount+=allocated;proof.append({'case':snapshot_row(case),'review':snapshot_row(review),'journal':snapshot_row(journal),'allocated_principal':allocated})
 return amount,proof


async def payroll_recovery_available_adjustment(db,*,company_id,calculation_id,payment_date):
 """Required create/posting cap hook: restored principal less actual collection."""
 ids=await sick_settlement_chain(db,company_id=company_id,calculation_id=calculation_id)
 recognition,_=await recognition_adjustments(db,company_id=company_id,calculation_ids=ids,as_of=payment_date)
 active,_=await active_income_events(db,company_id=company_id,calculation_ids=ids,as_of=payment_date)
 return recognition-sum((e.principal_amount+e.penalty_amount for e in active),D(0))


async def _settlement_records(db,*,company_id,calc,ids,on):
 payments=list((await db.scalars(select(Payment).where(Payment.company_id==company_id,Payment.payroll_calculation_id.in_(ids)).order_by(Payment.id))).all())
 advances=list((await db.scalars(select(Advance).where(Advance.company_id==company_id,Advance.payroll_period_id==calc.payroll_period_id,Advance.employment_contract_id==calc.employment_contract_id).order_by(Advance.id))).all())
 reserved=D(0);cash_reserved=D(0);competing=D(0);proof=[]
 for kind,rows in (('payment',payments),('advance',advances)):
  for row in rows:
   field=JournalEntry.payroll_disbursement_id if kind=='payment' else JournalEntry.payroll_advance_id
   journal=await db.scalar(select(JournalEntry).where(JournalEntry.company_id==company_id,field==row.id,JournalEntry.reversal_of_id.is_(None)))
   reversal=await db.scalar(select(JournalEntry).where(JournalEntry.company_id==company_id,JournalEntry.reversal_of_id==journal.id,JournalEntry.status=='posted')) if journal else None
   active=not (kind=='payment' and row.cancelled_at is not None) and not (reversal and reversal.entry_date<=on)
   if active and row.payment_date>on:raise Error('Collection cannot consume income reserved by a later payment')
   if journal and journal.status=='reversed' and reversal is None:raise Error('Unexplained reversal cannot finance collection')
   if active:
    cash=D(row.amount if kind=='payment' else row.paid_amount);withheld=D(row.withheld_amount)
    reserved+=cash+withheld;competing+=withheld
    if kind=='payment':cash_reserved+=cash
   proof.append({'kind':kind,'row':snapshot_row(row),'journal':snapshot_row(journal) if journal else None,'reversal':snapshot_row(reversal) if reversal else None,'active':bool(active)})
 # The original V1 partial payment already consumed this advance. Replay
 # the same component order before deriving a residual for the recovery.
 if {item['kind'] for item in proof if item['active']} == {'advance', 'payment'}:
  proof.sort(key=lambda item: item['kind'] != 'advance')
 from app.services.payroll_sick_settlement_service import available_return_credit
 credit=await available_return_credit(db,company_id=company_id,calculation_ids=ids,kind='employee',from_date=on)
 return reserved-credit,cash_reserved,competing,proof,credit


async def capture_income_capacity(db,*,company_id,case,debt,data):
 calc=await db.scalar(select(Calculation).where(Calculation.company_id==company_id,Calculation.id==data.income_calculation_id))
 contract=await db.get(EmploymentContract,calc.employment_contract_id) if calc else None
 if calc is None or contract is None or contract.company_id!=company_id or contract.employee_id!=case.employee_id:raise Error('Actual current employee income required')
 await require_current_calculation(db,calculation=calc,error_type=Error)
 if calc.currency_code!='UAH':raise Error('Recovery authority and source must use UAH')
 journals=await recognized_sick_chain(db,company_id=company_id,calculation_id=calc.id,as_of=data.collection_date,error_type=Error)
 ids=await sick_settlement_chain(db,company_id=company_id,calculation_id=calc.id)
 statutory=await db.scalar(select(Result).where(Result.company_id==company_id,Result.payroll_calculation_id==calc.id))
 if statutory is None:raise Error('Recognized complete statutory income required')
 from app.services.payroll_psp_monthly_service import calculation_psp_decision
 binding,decision=await calculation_psp_decision(db,company_id=company_id,calculation_id=calc.id)
 if binding is None:raise Error('Native classified monthly income decision required')
 lines=list((await db.scalars(select(Earning).where(Earning.company_id==company_id,Earning.payroll_calculation_id==calc.id).order_by(Earning.id))).all())
 classification={x['payroll_calculation_line_id']:x['classification'] for x in decision.source_snapshot['incomes'] if x['calculation_id']==calc.id}
 if set(classification)!={x.id for x in lines} or any(v not in {'salary','leave','sick','severance'} for v in classification.values()):raise Error('Every income source requires actual native wage/protected classification')
 taxes=list((await db.scalars(select(TaxLine).where(TaxLine.company_id==company_id,TaxLine.payroll_statutory_result_id==statutory.id).order_by(TaxLine.id))).all())
 if any(x.component=='personal_income_tax' and x.exemption_applied for x in taxes):raise Error('Mixed tax-exempt income requires independently reviewed allocation before recovery')
 from app.services.payroll_deduction_execution_service import active_instructions
 if await active_instructions(db,company_id,case.employee_id,data.collection_date):raise Error('Combined PSP and other execution claims require the coordinated legal allocator; existing claims cannot be bypassed')
 from app.models.payroll_deduction_result import PayrollDeductionResult
 deduction=await db.scalar(select(PayrollDeductionResult).where(PayrollDeductionResult.company_id==company_id,PayrollDeductionResult.payroll_calculation_id==calc.id))
 if deduction and deduction.deduction_amount:raise Error('Existing monthly deduction requires coordinated actual settlement allocation')
 authority,rule,doc=await verified_evidence(db,company_id=company_id,employee_id=case.employee_id,evidence_id=data.authority_evidence_id,kind='collection_authority')
 if not rule.applicable_from<=data.collection_date or (rule.applicable_to and data.collection_date>rule.applicable_to) or not document_covers(doc, data.collection_date):raise Error('Actual applicable collection authority required at payment date')
 # Scope and amount are independently evidenced, not guessed from the 100% fine.
 if rule.collection_base_mode!='remaining_taxable_post_tax_income':raise Error('Unsupported documented collection base')
 reviewed=await db.scalar(select(Review).where(Review.company_id==company_id,Review.case_id==case.id))
 if reviewed is None or rule.employee_receivable_account_id!=reviewed.employee_receivable_account_id or (debt.penalty and rule.penalty_liability_account_id!=reviewed.penalty_liability_account_id):
  raise Error('Changed recovery accounting authority requires coordinated receivable reclassification')
 restored,recognition=await recognition_adjustments(db,company_id=company_id,calculation_ids=ids,as_of=data.collection_date)
 reserved,cash_paid,competing,payments,returns=await _settlement_records(db,company_id=company_id,calc=calc,ids=ids,on=data.collection_date)
 active,event_proof=await active_income_events(db,company_id=company_id,calculation_ids=ids,as_of=data.collection_date)
 recovery_reserved=sum((e.principal_amount+e.penalty_amount for e in active),D(0))
 from app.services.payroll_severance_payment_service import severance_net
 protected=await severance_net(db,company_id=company_id,payroll_calculation_id=calc.id)
 if protected or any(x.line_type=='severance' for x in lines):raise Error('Protected or mixed severance requires exact coordinated paid-income allocation; no inferred payment priority')
 if returns:raise Error('Payroll return requires coordinated recovery capacity proof')
 available=D(statutory.net_amount)+restored-reserved-recovery_reserved
 if available<0:raise Error('Income is already exhausted by actual payments and reviewed collections')
 taxable=max(D(0),available-protected)
 ceiling=(taxable*rule.maximum_percentage/D(100)).quantize(D('.01'),rounding=ROUND_DOWN)
 body=canonical({'schema':'psp-recovery-income-source-v1','calculation':await recovery_calculation_snapshot(db,calc),'contract':snapshot_row(contract),
  'statutory':snapshot_row(statutory),'tax_lines':[snapshot_row(t) for t in taxes],'earning_lines':[snapshot_row(x) for x in lines],
  'binding':snapshot_row(binding),'decision':snapshot_row(decision),'accrual_journals':[snapshot_row(j) for j in journals],
  'recognition':recognition,'settlements':payments,'return_credit':returns,'recovery_events':[snapshot_row(e) for e in event_proof],
  'authority':snapshot_row(authority),'available':available,'protected':protected,'ceiling':ceiling,'collection_date':data.collection_date})
 capacity=VerifiedIncomeCapacity(company_id,case.employee_id,calc.id,data.collection_date,available,protected,D(0),D(0),ceiling,authority.source_sha256,source_hash(body))
 return capacity,body


@serialized_payroll_mutation(Error)
async def collect_recovery_from_salary(db,*,company_id,case_id,data,actor_id):
 payload={'case_id':case_id,**data.model_dump(mode='json')};fingerprint=source_hash(payload)
 old=await db.scalar(select(Event).where(Event.company_id==company_id,Event.request_key==data.request_key))
 if old:
  if old.case_id!=case_id or old.fingerprint!=fingerprint:raise Error('Recovery collection request conflict')
  await recovery_position(db,company_id=company_id,case_id=case_id,as_of=data.collection_date);return old
 case,review,debt,events,state=await recovery_position(db,company_id=company_id,case_id=case_id,as_of=data.collection_date)
 if any(e.occurred_on>data.collection_date for e in events):raise Error('Collection cannot precede recorded recovery events')
 if state.annual_transfer_principal or state.annual_transfer_penalty:
  raise Error('Active annual disclosure requires reconciliation before further salary collection')
 capacity,income=await capture_income_capacity(db,company_id=company_id,case=case,debt=debt,data=data)
 plan=plan_collection(company_id=company_id,employee_id=case.employee_id,debt=debt,remaining=state,income=capacity,principal=data.principal,penalty=data.penalty)
 if plan.cash_after and (data.bank_account_id is None)==(data.cash_desk_id is None):raise Error('Actual positive cash settlement needs exactly one bank or cash source')
 if not plan.cash_after and (data.bank_account_id or data.cash_desk_id):raise Error('Zero cash collection must not manufacture a bank/cash payment')
 from app.services.payroll_psp_recovery_paid_source import capture_recovery_paid_source
 if data.bank_account_id:
  from app.models.payroll_insurance_funding import PayrollInsuranceFunding as Funding
  if await db.scalar(select(Funding.id).where(Funding.company_id==company_id,
          Funding.bank_account_id==data.bank_account_id).limit(1)):
   raise Error('Insurer special account cannot settle payroll recovery')
 paid=await capture_recovery_paid_source(db,company_id=company_id,case=case,review=review,income=income,plan=plan,
      data=data,prior_events=[snapshot_row(e) for e in events])
 body=canonical({'schema':'psp-recovery-withholding-source-v1','case':snapshot_row(case),'review':snapshot_row(review),
  'prior_events':[snapshot_row(e) for e in events],'income':income,'paid_income':paid,'plan':asdict(plan),'payload':payload})
 async with db.begin_nested():
  await ensure_period_open(company_id,data.collection_date,db)
  roles=await resolve_company_account_roles(db,company_id=company_id,roles=(Role.PAYROLL_NET_PAYABLE,))
  journal=JournalEntry(company_id=company_id,entry_date=data.collection_date,status='draft',created_by=actor_id,description=f'Actual PSP recovery collection, case {case.id}')
  journal.lines=[JournalEntryLine(line_no=1,account_id=roles[Role.PAYROLL_NET_PAYABLE].id,debit=plan.principal+plan.penalty,credit=D(0),description='Actual withholding within evidenced limit'),
   JournalEntryLine(line_no=2,account_id=review.employee_receivable_account_id,debit=D(0),credit=plan.principal+plan.penalty,description='Settle employee recovery receivable; no second PIT accrual')]
  db.add(journal);await db.flush()
  payment=None
  # Draft payment is created before the immutable Event. Its cap hook sees the
  # reclassification and already completed events; the requested cash already
  # subtracts this new collection. Deferred SQL requires both new rows together.
  with _prepare(db):
   if plan.cash_after:
    from app.services.payroll_disbursement_service import create_payroll_disbursement
    payment=await create_payroll_disbursement(db,company_id=company_id,payroll_calculation_id=data.income_calculation_id,
     bank_account_id=data.bank_account_id,cash_desk_id=data.cash_desk_id,payment_date=data.collection_date,created_by=actor_id,amount=plan.cash_after,request_key='psp-recovery:'+data.request_key)
   row=Event(company_id=company_id,employee_id=case.employee_id,case_id=case.id,kind='withholding',occurred_on=data.collection_date,
    principal_amount=plan.principal,penalty_amount=plan.penalty,income_calculation_id=data.income_calculation_id,disbursement_id=payment.id if payment else None,
    journal_entry_id=journal.id,source_snapshot=body,source_sha256=source_hash(body),request_key=data.request_key,fingerprint=fingerprint,created_by=actor_id)
   db.add(row);await db.flush()
   from app.services.accounting_posting import post_journal_entry
   await post_journal_entry(db,company_id,journal.id)
   if payment:
    from app.services.payroll_disbursement_service import generate_and_post_payroll_disbursement_journal
    await generate_and_post_payroll_disbursement_journal(db,company_id=company_id,payroll_disbursement_id=payment.id,created_by=actor_id)
 return row


async def recovery_settlement_adjustment(db,*,company_id,calculation_id,as_of):
 ids=await sick_settlement_chain(db,company_id=company_id,calculation_id=calculation_id)
 recognition,_=await recognition_adjustments(db,company_id=company_id,calculation_ids=ids,as_of=as_of)
 active,_=await active_income_events(db,company_id=company_id,calculation_ids=ids,as_of=as_of,strict_chronology=False)
 return recognition-sum((e.principal_amount+e.penalty_amount for e in active),D(0))
