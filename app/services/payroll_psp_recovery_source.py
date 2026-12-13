"""Reload native immutable approvals and actual documentary evidence.

No numerical input on a request becomes an assessed debt. Source collection is
read-only; caller owns a company-serialized transaction and independent review.
"""
from datetime import date
from decimal import Decimal as D
from sqlalchemy import select,text
from pydantic import TypeAdapter
from app.models.company import Company
from app.models.payroll import PayrollCalculation
from app.models.payroll_psp import PayrollPSPDocument as Document
from app.models.payroll_psp_recovery import PayrollPSPRecoveryEvidence as Evidence
from app.models.payroll_tax_policy_correction import PayrollTaxPolicyCorrectionRequest as Request,PayrollTaxPolicyCorrectionReview as Review
from app.models.payroll_sick_correction_application import PayrollSickCorrectionApplication as Application,PayrollSickPayrollRevision as Revision
from app.schemas.payroll_psp_recovery import Facts
from app.schemas.payroll_tax_policy_correction import TaxPolicyCorrectionCreate
from app.services.payroll_psp_proof import document_manifest_entry
from app.services.payroll_tax_policy_correction_source import canonical,snapshot_row,source_hash
from app.services.payroll_psp_recalculation_service import stored_batch
from app.services.payroll_revision_service import require_current_calculation
from app.services.payroll_sick_financial_sources import recognized_sick_chain
from app.services.payroll_psp_recovery_plan import RecoveryError as Error,RecoveryKind,TaxCorrectionFact,assess_debt

FACTS=TypeAdapter(Facts)
DOC_KINDS={'actual_withholding':'psp_actual_withholding','collection_authority':'psp_collection_authority',
 'employer_coverage':'psp_employer_coverage','employer_repayment':'psp_employer_repayment',
 'personal_repayment':'psp_personal_repayment','annual_declaration':'psp_annual_declaration','event_reversal':'psp_recovery_reversal'}


async def recovery_calculation_snapshot(db, calculation):
 """Retain the database-owned creation witness as well as every ORM column."""
 xid=await db.scalar(text('SELECT history_creation_xid::text FROM payroll_calculations WHERE company_id=:company AND id=:calculation'),
  {'company':calculation.company_id,'calculation':calculation.id})
 if xid is None:raise Error('Native payroll creation witness required for recovery')
 return dict(snapshot_row(calculation),history_creation_xid=xid)


async def document_source(db,*,company_id,employee_id,document_id,kind):
 row=await db.scalar(select(Document).where(Document.company_id==company_id,Document.employee_id==employee_id,Document.id==document_id).execution_options(populate_existing=True))
 if row is None or row.subject_key!='employee' or row.document_kind!=DOC_KINDS[kind]:raise Error('Exact actual recovery document classification and employee required')
 body=document_manifest_entry(row)
 if row.source_kind=='existing_tax_evidence':
  from app.services.payroll_psp_claim_service import _generic_evidence,_row_snapshot
  original=await _generic_evidence(db,company_id=company_id,employee_id=employee_id,identifier=row.existing_tax_evidence_id)
  if _row_snapshot(original)!=row.source_evidence_snapshot:raise Error('Underlying external evidence changed')
 return row,body


def document_covers(document, on):
 """The issuer's period and the reviewed rule must both cover the operation."""
 return (document.received_on <= on
         and (document.valid_from is None or document.valid_from <= on)
         and (document.valid_to is None or on <= document.valid_to))


async def verified_evidence(db,*,company_id,employee_id,evidence_id,kind=None):
 row=await db.scalar(select(Evidence).where(Evidence.company_id==company_id,Evidence.employee_id==employee_id,Evidence.id==evidence_id).execution_options(populate_existing=True))
 if row is None or (kind and row.kind!=kind):raise Error('Actual independently reviewed recovery evidence missing')
 facts=FACTS.validate_python(row.facts)
 document,body=await document_source(db,company_id=company_id,employee_id=employee_id,document_id=row.document_id,kind=row.kind)
 if row.verified_by==document.created_by or body!=row.source_snapshot or source_hash(body)!=row.source_sha256:
  raise Error('Recovery evidence lacks independent review or exact original document provenance')
 expected=dict(document_id=row.document_id,facts=row.facts,verification_reference=row.verification_reference,request_key=row.request_key)
 if source_hash(expected)!=row.fingerprint:raise Error('Recovery evidence fingerprint mismatch')
 return row,facts,document


async def capture_case(db,*,company_id,data,frozen_claim_context=None):
 if getattr(data, 'source_kind', None) == 'employment_expansion':
  from app.services.payroll_employment_recovery import capture_case_source
  return await capture_case_source(db, company_id=company_id, data=data)
 company=await db.get(Company,company_id)
 if company is None or not company.edrpou:raise Error('Native employer identity required')
 employer_key='UA:'+company.edrpou
 anchor=await db.scalar(select(Request).where(Request.company_id==company_id,Request.id==data.recalculation_anchor_request_id))
 if anchor is None or anchor.employee_id!=data.employee_id:raise Error('Native employee recalculation anchor missing')
 parsed=TaxPolicyCorrectionCreate.model_validate(anchor.payload)
 if parsed.recalculation_basis is None:raise Error('Recovery requires a complete PSP-only recalculation batch')
 requests=await stored_batch(db,company_id=company_id,command=parsed.recalculation_basis.command)
 if not requests:raise Error('Recalculation batch absent')
 if data.kind=='pcu_169_4_4' and any(
  any(e['kind']=='verified_169_2_4_violation' for e in req.source_snapshot.get('psp_claim_context',{}).get('lifecycle_events',[]))
  and req.source_snapshot.get('psp_claim_context',{}).get('restoration') is None for req in requests):
  raise Error('Known un-restored 169.2.4 violation cannot be reclassified as penalty-free ordinary recalculation')
 authority,authority_facts,authority_doc=await verified_evidence(db,company_id=company_id,employee_id=data.employee_id,evidence_id=data.authority_evidence_id,kind='collection_authority')
 withholding={};evidence_rows=[authority]
 for identifier in data.actual_withholding_evidence_ids:
  evidence,facts,document=await verified_evidence(db,company_id=company_id,employee_id=data.employee_id,evidence_id=identifier,kind='actual_withholding')
  if facts.payroll_period_id in withholding or facts.issuer_employer_key!=employer_key:raise Error('Duplicate or unrelated employer withholding statement')
  withholding[facts.payroll_period_id]=(evidence,facts,document);evidence_rows.append(evidence)
 if set(withholding)!={r.payroll_period_id for r in requests}:raise Error('Every recalculated month requires actual original withholding proof')
 members=[];corrections=[];assessed_on=data.assessed_on
 if assessed_on<max(date.fromisoformat(r.payload['correction_date']) for r in requests):raise Error('Assessment cannot predate completed native recalculation')
 for req in requests:
  review=await db.scalar(select(Review).where(Review.company_id==company_id,Review.request_id==req.id))
  app=await db.get(Application,review.application_id) if review else None
  if (review is None or app is None or app.company_id!=company_id or app.source_kind!='tax_policy'
      or review.reviewed_by==req.created_by or review.reviewed_fingerprint!=req.fingerprint or review.reviewed_source_sha256!=req.source_sha256):raise Error('Complete actual independent recalculation application required')
  revisions=list((await db.scalars(select(Revision).where(Revision.company_id==company_id,Revision.application_id==app.id).order_by(Revision.original_calculation_id))).all())
  original_ids=sorted(req.source_snapshot['calculation_ids'])
  if sorted(x.original_calculation_id for x in revisions)!=original_ids:raise Error('Actual withholding recovery requires complete recognized correction ledger; unposted theoretical source is insufficient')
  evidence,facts,document=withholding[req.payroll_period_id]
  if (sorted(facts.original_calculation_ids)!=original_ids or facts.actual_pit_withheld!=sum((D(x.original_financial['personal_income_tax']) for x in revisions),D(0))
      or facts.withholding_date>app.correction_date or document.received_on>assessed_on):raise Error('Actual original withholding differs from exact reviewed PSP-only source; another unpaid-tax issue cannot be silently folded into this case')
  recognized=[]
  for rev in revisions:
   new=await db.get(PayrollCalculation,rev.replacement_calculation_id)
   if new is None or new.company_id!=company_id:raise Error('Missing native successor')
   await require_current_calculation(db,calculation=new,error_type=Error)
   journals=await recognized_sick_chain(db,company_id=company_id,calculation_id=new.id,as_of=assessed_on,error_type=Error)
   before=rev.original_financial;after=rev.replacement_financial
   unchanged=all(D(before[k])==D(after[k]) for k in ('employer_gross','insurer_gross','military_levy','employer_contribution'))
   corrections.append(TaxCorrectionFact(rev.id,req.payroll_period_id,company_id,data.employee_id,app.correction_date,
    D(before['personal_income_tax']),D(after['personal_income_tax']),D(before['net']),D(after['net']),D(before['gross']),D(after['gross']),unchanged,req.id,review.id,req.source_sha256))
   recognized.append(dict(calculation=await recovery_calculation_snapshot(db,new),journals=[snapshot_row(j) for j in journals]))
  members.append(dict(request=snapshot_row(req),review=snapshot_row(review),application=snapshot_row(app),revisions=[snapshot_row(x) for x in revisions],recognized=recognized))
 violations=[];coverage=None;context=None
 if data.kind=='pcu_169_2_4':
  evidence,coverage,document=await verified_evidence(db,company_id=company_id,employee_id=data.employee_id,evidence_id=data.employer_coverage_evidence_id,kind='employer_coverage');evidence_rows.append(evidence)
  from app.services.payroll_psp_claim_context import load_approved_psp_claim_context
  context=(frozen_claim_context if frozen_claim_context is not None else
   (await load_approved_psp_claim_context(db,company_id=company_id,employee_id=data.employee_id,income_month=assessed_on.replace(day=1),claim_id=data.violation_claim_id)).proof)
  # Only an already independently reviewed immutable Case may supply the frozen
  # context. Later authentic claims must not erase the existing receivable.
  if frozen_claim_context is not None:
   from app.models.payroll_psp import PayrollPSPClaim,PayrollPSPClaimReview
   for ref in context['approved_lineage']:
    old_claim=await db.get(PayrollPSPClaim,ref['claim_id']);old_review=await db.get(PayrollPSPClaimReview,ref['review_id'])
    if old_claim is None or old_review is None or old_claim.company_id!=company_id or old_claim.employee_id!=data.employee_id or old_claim.fingerprint!=ref['claim_fingerprint'] or old_review.reviewed_fingerprint!=ref['reviewed_fingerprint'] or old_review.document_manifest_sha256!=ref['document_manifest_sha256']:
     raise Error('Frozen recovery violation provenance changed')

  violations=sorted(e['event_sha256'] for e in context['lifecycle_events'] if e['kind']=='verified_169_2_4_violation')
  if (not violations or sorted(coverage.violation_ids)!=violations or employer_key not in coverage.all_employer_keys or document.received_on>assessed_on):raise Error('All-employer scope does not match actual approved violations')
  for employer,document_id in coverage.withdrawal_document_ids.items():
   withdrawal=await db.scalar(select(Document).where(Document.company_id==company_id,Document.employee_id==data.employee_id,Document.id==document_id))
   if withdrawal is None or withdrawal.document_kind!='application' or withdrawal.valid_from!=coverage.violation_month or withdrawal.received_on>assessed_on:raise Error('Actual received withdrawal to every named employer required')
   document_manifest_entry(withdrawal)
 if not (authority_facts.applicable_from<=assessed_on and (authority_facts.applicable_to is None or assessed_on<=authority_facts.applicable_to)) or not document_covers(authority_doc, assessed_on):raise Error('Collection authority not applicable/received at assessment')
 debt=assess_debt(company_id=company_id,employee_id=data.employee_id,kind=RecoveryKind(data.kind),expected_revision_ids=tuple(f.revision_id for f in corrections),corrections=tuple(corrections),violation_ids=tuple(violations),assessed_on=assessed_on)
 source=canonical(dict(schema='psp-recovery-case-source-v1',company_id=company_id,employee_id=data.employee_id,employer_key=employer_key,
  members=members,evidence=[snapshot_row(x) for x in sorted(evidence_rows,key=lambda x:x.id)],claim_context=context,
  principal=debt.principal,penalty=debt.penalty,assessed_on=debt.assessed_on,violation_ids=violations))
 return debt,source,authority_facts
