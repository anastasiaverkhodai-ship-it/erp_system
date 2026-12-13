"""No public debt amount, repayment date or approved Boolean grants PSP rights."""
from datetime import date
from decimal import Decimal
from typing import Annotated,Literal,Union
from pydantic import BaseModel,ConfigDict,Field,model_validator,StrictBool,model_serializer,field_validator

ID=Annotated[int,Field(gt=0,strict=True)]
Money=Annotated[Decimal,Field(ge=0,max_digits=18,decimal_places=2,allow_inf_nan=False)]
EmployerKey=Annotated[str,Field(pattern=r'^UA:[0-9]{8}(?:[0-9]{2})?$')]

class Strict(BaseModel):
 model_config=ConfigDict(extra='forbid',str_strip_whitespace=True)

class ActualWithholding(Strict):
 kind:Literal['actual_withholding']
 payroll_period_id:ID
 original_calculation_ids:list[ID]=Field(min_length=1)
 actual_pit_withheld:Money
 withholding_date:date
 issuer_employer_key:EmployerKey
 source_transaction_references:list[str]=Field(min_length=1)

class RevisionPrincipal(Strict):
 revision_id:ID
 principal:Money

 @field_validator('principal', mode='before')
 @classmethod
 def exact(cls, value):
  if isinstance(value, (bool, float)):
   raise ValueError('Use an exact decimal amount for each reviewed revision')
  return value

 @model_serializer(mode='wrap')
 def normalized(self, handler):
  return dict(handler(self), principal=format(self.principal, '.2f'))


class RecoveryAllocation(Strict):
 case_id:ID
 income_calculation_id:ID
 collection_date:date
 revisions:list[RevisionPrincipal]=Field(min_length=2)

 @model_validator(mode='after')
 def complete(self):
  if len({r.revision_id for r in self.revisions}) != len(self.revisions) or not any(r.principal for r in self.revisions):
   raise ValueError('Unique revision attribution with positive total required')
  return self


class CollectionAuthority(Strict):
 kind:Literal['collection_authority']
 applicable_from:date
 applicable_to:date|None=None
 legal_basis_reference:str=Field(min_length=10,max_length=2000)
 maximum_percentage:Decimal=Field(gt=0,le=100,max_digits=7,decimal_places=4,allow_inf_nan=False)
 aggregate_includes_other_deductions:Literal[True]
 taxable_post_tax_income_only:Literal[True]
 employee_receivable_account_id:ID
 penalty_liability_account_id:ID|None=None
 accounting_basis_reference:str=Field(min_length=10,max_length=2000)
 collection_base_mode:Literal['remaining_taxable_post_tax_income']
 allocation:RecoveryAllocation|None=None

 @model_serializer(mode='wrap')
 def preserve_prior_document(self,handler):
  facts=handler(self)
  if self.allocation is None:
   facts.pop('allocation',None)
  return facts

 @model_validator(mode='after')
 def consistent(self):
  if self.allocation and (self.allocation.collection_date < self.applicable_from or
                          (self.applicable_to and self.allocation.collection_date > self.applicable_to)):
   raise ValueError('Reviewed allocation date outside authority interval')
  if self.applicable_to and self.applicable_to<self.applicable_from:raise ValueError('Invalid authority interval')
  return self

class EmployerCoverage(Strict):
 kind:Literal['employer_coverage']
 violation_ids:list[str]=Field(min_length=1)
 violation_month:date
 all_employer_keys:list[EmployerKey]=Field(min_length=1)
 all_employers_declared_by_taxpayer:Literal[True]
 withdrawal_document_ids:dict[EmployerKey,ID]
 @model_validator(mode='after')
 def exact_members(self):
  if self.violation_month.day!=1 or len(set(self.all_employer_keys))!=len(self.all_employer_keys):raise ValueError('Unique employers and exact violation month required')
  if set(self.withdrawal_document_ids)!=set(self.all_employer_keys):raise ValueError('Actual withdrawal receipt required for every employer')
  return self

class EmployerRepayment(Strict):
 kind:Literal['employer_repayment']
 employer_key:EmployerKey
 employee_identity_reference:str=Field(min_length=1,max_length=50)
 violation_ids:list[str]=Field(min_length=1)
 assessed_principal:Money
 assessed_penalty:Money
 repaid_principal:Money
 repaid_penalty:Money
 fully_repaid_on:date|None=None
 withdrawal_received_on:date
 source_operation_references:list[str]=Field(min_length=1)
 @model_validator(mode='after')
 def consistent(self):
  if self.assessed_penalty!=self.assessed_principal:raise ValueError('169.2.4 penalty is100percent of principal')
  if self.repaid_principal>self.assessed_principal or self.repaid_penalty>self.assessed_penalty:raise ValueError('Statement overpayment is not recovery proof')
  fully=self.repaid_principal==self.assessed_principal and self.repaid_penalty==self.assessed_penalty
  if self.fully_repaid_on and (not fully or self.fully_repaid_on<self.withdrawal_received_on):raise ValueError('False full repayment date')
  return self

class PersonalRepayment(Strict):
 kind:Literal['personal_repayment']
 case_id:ID
 principal:Money
 penalty:Money
 paid_on:date
 accepted_annual_declaration_reference:str=Field(min_length=8,max_length=1000)
 actual_budget_payment_reference:str=Field(min_length=8,max_length=1000)

class AnnualDeclaration(Strict):
 kind:Literal['annual_declaration']
 case_id:ID
 tax_year:int=Field(ge=2026,le=2026)
 principal:Money
 penalty:Money
 declaration_reference:str=Field(min_length=8,max_length=1000)
 statement_received_on:date
 termination_contract_id:ID|None=None

class EventReversal(Strict):
 kind:Literal['event_reversal']
 event_id:ID
 reversed_on:date
 original_source_sha256:str=Field(pattern=r'^[0-9a-f]{64}$')
 actual_reversal_reference:str=Field(min_length=10,max_length=1000)

Facts=Annotated[Union[ActualWithholding,CollectionAuthority,EmployerCoverage,EmployerRepayment,PersonalRepayment,AnnualDeclaration,EventReversal],Field(discriminator='kind')]

class RecoveryEvidenceCreate(Strict):
 document_id:ID
 facts:Facts
 verification_reference:str=Field(min_length=10,max_length=1000)
 request_key:str=Field(min_length=1,max_length=120)

class RecoveryCaseCreate(Strict):
 employee_id:ID
 kind:Literal['pcu_169_4_4','pcu_169_2_4']
 recalculation_anchor_request_id:ID
 assessed_on:date
 actual_withholding_evidence_ids:list[ID]=Field(min_length=1)
 authority_evidence_id:ID
 employer_coverage_evidence_id:ID|None=None
 violation_claim_id:ID|None=None
 reason:str=Field(min_length=10,max_length=2000)
 request_key:str=Field(min_length=1,max_length=120)
 @model_validator(mode='after')
 def violation_proof(self):
  if self.kind=='pcu_169_2_4' and (not self.employer_coverage_evidence_id or not self.violation_claim_id):raise ValueError('Actual violation claim and all-employer withdrawal evidence required')
  if self.kind=='pcu_169_4_4' and (self.employer_coverage_evidence_id or self.violation_claim_id):raise ValueError('Ordinary recalculation is a separate statutory branch')
  if len(set(self.actual_withholding_evidence_ids))!=len(self.actual_withholding_evidence_ids):raise ValueError('Duplicate withholding document')
  return self

class RecoveryReviewCreate(Strict):
 review_reference:str=Field(min_length=10,max_length=1000)

class RecoveryCollectionCreate(Strict):
 income_calculation_id:ID
 collection_date:date
 principal:Money
 penalty:Money
 authority_evidence_id:ID
 bank_account_id:ID|None=None
 cash_desk_id:ID|None=None
 request_key:str=Field(min_length=1,max_length=120)
 # Cash is derived from the genuine income balance; zero cash requires no bank.

class RecoveryExternalEventCreate(Strict):
 evidence_id:ID
 request_key:str=Field(min_length=1,max_length=120)

class RecoveryReversalCreate(Strict):
 evidence_id:ID
 request_key:str=Field(min_length=1,max_length=120)

class RestorationCreate(Strict):
 employer_coverage_evidence_id:ID
 external_employer_evidence_ids:list[ID]=Field(default_factory=list)
 as_of:date
 request_key:str=Field(min_length=1,max_length=120)
