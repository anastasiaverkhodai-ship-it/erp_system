"""Restoration proof is derived from complete genuine employer repayment evidence."""
from dataclasses import replace
from decimal import Decimal as D
from sqlalchemy import select
from app.models.employee import Employee
from app.models.payroll_psp import PayrollPSPDocument as Document
from app.models.payroll_psp_recovery import PayrollPSPRestorationProof as Proof
from app.services.payroll_psp_recovery_source import verified_evidence
from app.services.payroll_psp_recovery_service import recovery_position
from app.services.payroll_psp_recovery_plan import RecoveryError as Error, EmployerRepaymentProof, plan_restoration
from app.services.payroll_tax_policy_correction_source import source_hash,snapshot_row,canonical
from app.services.payroll_mutation_guard import serialized_payroll_mutation
from app.services.payroll_psp_proof import document_manifest_entry
from calendar import monthrange
from datetime import date


async def capture_restoration(db,*,company_id,case_id,data):
 case,review,debt,events,state=await recovery_position(db,company_id=company_id,case_id=case_id,as_of=data.as_of)
 if case.kind!='pcu_169_2_4' or state.fully_repaid_on is None:raise Error('Restoration requires actual full payment of this violation principal and penalty')
 # Historical evidence is frozen as of its stated source date. Later actual
 # reversals are checked separately at the requested entitlement month.
 events=[e for e in events if e.occurred_on<=data.as_of]
 coverage,facts,document=await verified_evidence(db,company_id=company_id,employee_id=case.employee_id,evidence_id=data.employer_coverage_evidence_id,kind='employer_coverage')
 if data.employer_coverage_evidence_id!=case.payload['employer_coverage_evidence_id'] or sorted(facts.violation_ids)!=list(debt.violation_ids):raise Error('Restoration cannot narrow reviewed violation/employer coverage')
 employee=await db.get(Employee,case.employee_id)
 if employee is None or employee.company_id!=company_id or not employee.tax_number:raise Error('Actual native taxpayer identity required for all-employer proof')
 subject=source_hash({'company_id':company_id,'employee_id':employee.id,'taxpayer_identity':employee.tax_number})
 own=case.source_snapshot['employer_key'];withdrawals={}
 for employer,identifier in facts.withdrawal_document_ids.items():
  row=await db.scalar(select(Document).where(Document.company_id==company_id,Document.employee_id==case.employee_id,Document.id==identifier))
  if row is None or row.received_on>data.as_of:raise Error('Actual received all-employer withdrawal required')
  withdrawals[employer]=row
 own_evidence=canonical({'schema':'psp-native-employer-repayment-v1','case':snapshot_row(case),'review':snapshot_row(review),
   'events':[snapshot_row(e) for e in events],'active_event_ids':list(state.active_event_ids),'fully_repaid_on':state.fully_repaid_on})
 own_hash=source_hash(own_evidence)
 proofs=[EmployerRepaymentProof(own,subject,tuple(debt.violation_ids),debt.principal,debt.penalty,state.principal_collected,state.penalty_collected,
  state.fully_repaid_on,withdrawals[own].received_on,own_hash,source_hash(snapshot_row(review)),data.as_of,data.as_of)]
 external=[]
 if len(set(data.external_employer_evidence_ids))!=len(data.external_employer_evidence_ids):raise Error('Duplicate employer statement')
 for identifier in data.external_employer_evidence_ids:
  row,proof,doc=await verified_evidence(db,company_id=company_id,employee_id=case.employee_id,evidence_id=identifier,kind='employer_repayment')
  if proof.employer_key==own or proof.employer_key not in withdrawals:raise Error('Unknown employer or duplicate native employer repayment source')
  if proof.employee_identity_reference!=employee.tax_number:raise Error('Employer statement concerns a different taxpayer identity')
  if proof.withdrawal_received_on!=withdrawals[proof.employer_key].received_on:raise Error('Employer repayment statement conflicts with actual withdrawal receipt')
  proofs.append(EmployerRepaymentProof(proof.employer_key,subject,tuple(proof.violation_ids),proof.assessed_principal,proof.assessed_penalty,
   proof.repaid_principal,proof.repaid_penalty,proof.fully_repaid_on,proof.withdrawal_received_on,row.source_sha256,
   source_hash(snapshot_row(row)),doc.issued_on,doc.received_on));external.append(row)
 plan=plan_restoration(employee_subject_sha256=subject,violation_ids=tuple(debt.violation_ids),complete_employer_keys=tuple(facts.all_employer_keys),
  employer_scope_review_sha256=source_hash(snapshot_row(coverage)),proofs=tuple(proofs),as_of=data.as_of)
 body=canonical({'schema':'psp-restoration-source-v1','company_id':company_id,'employee_id':case.employee_id,'case_id':case.id,
  'case_source_sha256':case.source_sha256,'employee_identity_sha256':subject,'coverage':snapshot_row(coverage),
  'withdrawals':[document_manifest_entry(withdrawals[key]) for key in sorted(withdrawals)],'own_employer':own_evidence,
  'external_evidence':[snapshot_row(x) for x in sorted(external,key=lambda x:x.id)],'violation_ids':list(plan.violation_ids),
  'employer_keys':list(plan.employer_keys),'fully_repaid_on':plan.fully_repaid_on,'eligible_from':plan.eligible_from,'payload':data.model_dump(mode='json')})
 return case,plan,body


@serialized_payroll_mutation(Error)
async def create_restoration_proof(db,*,company_id,case_id,data,actor_id):
 payload={'case_id':case_id,**data.model_dump(mode='json')};fingerprint=source_hash(payload)
 old=await db.scalar(select(Proof).where(Proof.company_id==company_id,Proof.request_key==data.request_key))
 if old:
  if old.case_id!=case_id or old.fingerprint!=fingerprint:raise Error('Restoration proof request conflict')
  await verify_restoration_proof(db,company_id=company_id,employee_id=old.employee_id,proof_id=old.id,income_month=old.eligible_from,violation_ids=old.source_snapshot['violation_ids'])
  return old
 case,plan,body=await capture_restoration(db,company_id=company_id,case_id=case_id,data=data)
 row=Proof(company_id=company_id,employee_id=case.employee_id,case_id=case.id,fully_repaid_on=plan.fully_repaid_on,
  eligible_from=plan.eligible_from,source_snapshot=body,source_sha256=source_hash(body),request_key=data.request_key,fingerprint=fingerprint,created_by=actor_id)
 db.add(row);await db.flush();return row


async def verify_restoration_proof(db,*,company_id,employee_id,proof_id,income_month,violation_ids):
 from app.schemas.payroll_psp_recovery import RestorationCreate
 row=await db.scalar(select(Proof).where(Proof.company_id==company_id,Proof.employee_id==employee_id,Proof.id==proof_id))
 if row is None or income_month<row.eligible_from or sorted(violation_ids)!=row.source_snapshot['violation_ids']:raise Error('Exact all-violation native restoration proof required; old proof cannot clear a new violation')
 _,plan,source=await capture_restoration(db,company_id=company_id,case_id=row.case_id,data=RestorationCreate.model_validate(row.source_snapshot['payload']))
 if source!=row.source_snapshot or source_hash(source)!=row.source_sha256:raise Error('Restoration financial/documentary source changed')
 # Recompute at the current entitlement month as well: a later reversal revokes
 # the factual premise without mutating the old historical proof.
 _,_,_,_,current=await recovery_position(db,company_id=company_id,case_id=row.case_id,as_of=date(income_month.year,income_month.month,monthrange(income_month.year,income_month.month)[1]))
 if current.fully_repaid_on is None or current.fully_repaid_on!=date.fromisoformat(row.source_snapshot['own_employer']['fully_repaid_on']):raise Error('Repayment was reversed or completed again later; fresh restoration proof required')
 return row


async def restore_verified_claim(db,*,company_id,employee_id,income_month,context,proof_id):
 """Native adapter only. Hook after cumulative approved events, before resolver."""
 violations=sorted(e['event_sha256'] for e in context.proof['lifecycle_events'] if e['kind']=='verified_169_2_4_violation')
 row=await verify_restoration_proof(db,company_id=company_id,employee_id=employee_id,proof_id=proof_id,income_month=income_month,violation_ids=violations)
 claim=replace(context.verified_claim,verified_full_violation_repayment_on=row.fully_repaid_on,full_repayment_proof_id='native-psp-restoration:'+str(row.id))
 return claim,{'schema':'psp-restoration-context-v1','id':row.id,'source_sha256':row.source_sha256,'violation_ids':violations,'fully_repaid_on':row.fully_repaid_on.isoformat(),'eligible_from':row.eligible_from.isoformat()}


async def augment_restoration_context(db,*,company_id,employee_id,income_month,context):
 """Deterministic native selection; no public claim fact can name a proof/date."""
 violations=sorted(e['event_sha256'] for e in context.proof['lifecycle_events'] if e['kind']=='verified_169_2_4_violation')
 if not violations:return context
 rows=list((await db.scalars(select(Proof).where(Proof.company_id==company_id,Proof.employee_id==employee_id,Proof.eligible_from<=income_month).order_by(Proof.id.desc()))).all())
 row=next((x for x in rows if x.source_snapshot['violation_ids']==violations),None)
 if row is None:return context
 verified=await verify_restoration_proof(db,company_id=company_id,employee_id=employee_id,proof_id=row.id,income_month=income_month,violation_ids=violations)
 addition={'schema':'psp-restoration-context-v1','id':row.id,'source_sha256':row.source_sha256,'violation_ids':violations,'fully_repaid_on':row.fully_repaid_on.isoformat(),'eligible_from':row.eligible_from.isoformat()}
 claim=context.verified_claim
 if claim is not None:claim=replace(claim,verified_full_violation_repayment_on=verified.fully_repaid_on,full_repayment_proof_id='native-psp-restoration:'+str(row.id))
 return replace(context,verified_claim=claim,proof={**context.proof,'schema':'psp-approved-claim-context-v3','restoration':addition})
