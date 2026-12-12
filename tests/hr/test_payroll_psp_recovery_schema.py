"""Synthetic boundary tests. No DB, legal approval or genuine document assertions."""
import importlib.util
from pathlib import Path
from decimal import Decimal as D
import pytest
from pydantic import ValidationError
path=Path(__file__).parents[2]/'app/schemas/payroll_psp_recovery.py'
spec=importlib.util.spec_from_file_location('psp_recovery_schema_scratch',path);m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)

def authority(**values):
 return dict(kind='collection_authority',applicable_from='2026-09-30',legal_basis_reference='SYNTHETIC applicable authority',maximum_percentage='20',aggregate_includes_other_deductions=True,taxable_post_tax_income_only=True,employee_receivable_account_id=3,accounting_basis_reference='SYNTHETIC accounting policy',collection_base_mode='remaining_taxable_post_tax_income',**values)

@pytest.mark.parametrize('bad',['NaN','Infinity','-1','100.0001','0'])
def test_fine_100_percent_never_substitutes_for_applicable_salary_collection_limit(bad):
 data=authority();data['maximum_percentage']=bad
 with pytest.raises(ValidationError):m.CollectionAuthority(**data)

@pytest.mark.parametrize('missing',['employee_receivable_account_id','accounting_basis_reference','legal_basis_reference','collection_base_mode'])
def test_actual_accounting_and_legal_basis_required(missing):
 data=authority();data.pop(missing)
 with pytest.raises(ValidationError):m.CollectionAuthority(**data)

@pytest.mark.parametrize('false',['aggregate_includes_other_deductions','taxable_post_tax_income_only'])
def test_caller_cannot_opt_out_of_other_claims_or_taxable_income_only(false):
 data=authority();data[false]=False
 with pytest.raises(ValidationError):m.CollectionAuthority(**data)

@pytest.mark.parametrize('bad',[dict(approved=True),dict(full_repayment_on='2026-09-01'),dict(lawful=True)])
def test_no_client_approval_or_restoration_flag(bad):
 with pytest.raises(ValidationError):m.RestorationCreate(employer_coverage_evidence_id=1,as_of='2026-09-30',request_key='SYNTHETIC',**bad)


def test_exact_all_employer_withdrawal_membership():
 data=dict(kind='employer_coverage',violation_ids=['v'],violation_month='2026-09-01',all_employer_keys=['UA:12345678','UA:87654321'],all_employers_declared_by_taxpayer=True,withdrawal_document_ids={'UA:12345678':1})
 with pytest.raises(ValidationError):m.EmployerCoverage(**data)
 data['withdrawal_document_ids']['UA:87654321']=2
 assert len(m.EmployerCoverage(**data).all_employer_keys)==2


def test_zero_liability_employer_statement_does_not_need_fake_payment():
 data=dict(kind='employer_repayment',employer_key='UA:87654321',employee_identity_reference='1234567890',violation_ids=['v'],assessed_principal='0',assessed_penalty='0',repaid_principal='0',repaid_penalty='0',fully_repaid_on=None,withdrawal_received_on='2026-09-30',source_operation_references=['SYNTHETIC reviewed no-liability reconciliation'])
 assert m.EmployerRepayment(**data).fully_repaid_on is None

@pytest.mark.parametrize('p,f,paid_p,paid_f',[('100','99','100','99'),('100','100','101','100'),('100','100','100','101')])
def test_external_statement_cannot_fake_penalty_or_overpayment(p,f,paid_p,paid_f):
 with pytest.raises(ValidationError):m.EmployerRepayment(kind='employer_repayment',employer_key='UA:87654321',employee_identity_reference='1234567890',violation_ids=['v'],assessed_principal=p,assessed_penalty=f,repaid_principal=paid_p,repaid_penalty=paid_f,withdrawal_received_on='2026-09-30',source_operation_references=['SYNTHETIC actual source'])


def test_ordinary_recalculation_cannot_receive_violation_penalty_scope():
 data=dict(employee_id=1,kind='pcu_169_4_4',recalculation_anchor_request_id=1,assessed_on='2026-09-30',actual_withholding_evidence_ids=[1],authority_evidence_id=2,employer_coverage_evidence_id=3,violation_claim_id=4,reason='SYNTHETIC source',request_key='SYNTHETIC')
 with pytest.raises(ValidationError):m.RecoveryCaseCreate(**data)
 data['kind']='pcu_169_2_4';assert m.RecoveryCaseCreate(**data).violation_claim_id==4

@pytest.mark.parametrize('bad',[True,-1,0,'1'])
def test_document_identity_strict_native_positive_id(bad):
 with pytest.raises(ValidationError):m.RecoveryExternalEventCreate(evidence_id=bad,request_key='SYNTHETIC')
