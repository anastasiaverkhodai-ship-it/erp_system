"""Synthetic pure financial examples; not authentic employer evidence."""
from dataclasses import replace
from datetime import date
from decimal import Decimal as D
import importlib.util,sys
from pathlib import Path
import pytest
path=Path(__file__).parents[2]/'app/services/payroll_psp_recovery_plan.py'
spec=importlib.util.spec_from_file_location('psp_recovery_plan_scratch',path)
m=importlib.util.module_from_spec(spec);sys.modules[spec.name]=m;spec.loader.exec_module(m)
H='a'*64
DAY=date(2026,12,8)

def correction(id=1,delta=D('100.00')):
 return m.TaxCorrectionFact(id,id,1,1,DAY,D('100.00'),D('100.00')+delta,D('900.00'),D('900.00')-delta,D('1000.00'),D('1000.00'),True,id,id,H)

def debt(kind=m.RecoveryKind.VIOLATION):
 return m.assess_debt(company_id=1,employee_id=1,kind=kind,expected_revision_ids=(1,),corrections=(correction(),),violation_ids=('v1',) if kind==m.RecoveryKind.VIOLATION else ())

def event(id,kind='withholding',p='0',f='0',on=DAY,rev=None):
 return m.RecoveryEvent(id,kind,on,D(p),D(f),H,rev)

def income(**kw):
 v=m.VerifiedIncomeCapacity(1,1,99,DAY,D('500'),D('0'),D('0'),D('0'),D('200'),H,H)
 return replace(v,**kw)

def proof(key='ours',paid=date(2026,12,10)):
 return m.EmployerRepaymentProof(key,H,('v1',),D('100'),D('100'),D('100'),D('100'),paid,DAY,H,H,date(2026,12,12),date(2026,12,13))

def restore(proofs,keys=('ours',)):
 return m.plan_restoration(employee_subject_sha256=H,violation_ids=('v1',),complete_employer_keys=keys,employer_scope_review_sha256=H,proofs=proofs,as_of=date(2026,12,31))

def test_ordinary_recalculation_has_no_automatic_penalty():
 assert debt(m.RecoveryKind.RECALCULATION).penalty==D(0)

def test_documented_violation_penalty_is_exactly_principal():
 x=debt();assert x.principal==D('100') and x.penalty==D('100')

def test_complete_batch_nets_credit_month_instead_of_cherry_picking():
 x=m.assess_debt(company_id=1,employee_id=1,kind=m.RecoveryKind.RECALCULATION,expected_revision_ids=(1,2),corrections=(correction(1),correction(2,D('-40'))))
 assert x.principal==D('60')

@pytest.mark.parametrize('bad',[(),(correction(),correction())])
def test_incomplete_or_duplicate_batch_rejected(bad):
 with pytest.raises(m.RecoveryError):m.assess_debt(company_id=1,employee_id=1,kind=m.RecoveryKind.RECALCULATION,expected_revision_ids=(1,),corrections=bad)

@pytest.mark.parametrize('changed',[dict(employee_id=2),dict(company_id=2),dict(replacement_gross=D('900')),dict(replacement_net=D('799')),dict(other_financial_components_unchanged=False),dict(source_sha256='fake')])
def test_forged_or_unrelated_source_rejected(changed):
 with pytest.raises(m.RecoveryError):m.assess_debt(company_id=1,employee_id=1,kind=m.RecoveryKind.RECALCULATION,expected_revision_ids=(1,),corrections=(replace(correction(),**changed),))

def test_no_debt_cannot_create_penalty():
 with pytest.raises(m.RecoveryError):m.assess_debt(company_id=1,employee_id=1,kind=m.RecoveryKind.VIOLATION,expected_revision_ids=(1,),corrections=(correction(delta=D('0')),),violation_ids=('v1',))

def test_violation_without_real_violation_identity_rejected():
 with pytest.raises(m.RecoveryError):m.assess_debt(company_id=1,employee_id=1,kind=m.RecoveryKind.VIOLATION,expected_revision_ids=(1,),corrections=(correction(),))

def test_partial_collection_carries_both_balances():
 x=m.position(debt(),(event(1,p='70',f='20'),),as_of=DAY)
 assert (x.principal_outstanding,x.penalty_outstanding,x.fully_repaid_on)==(D('30'),D('80'),None)

def test_principal_payment_alone_never_restores_violation():
 assert m.position(debt(),(event(1,p='100'),),as_of=DAY).fully_repaid_on is None

def test_later_payment_sets_exact_full_repayment_date():
 end=date(2027,1,8)
 x=m.position(debt(),(event(1,p='100',f='20'),event(2,f='80',on=end)),as_of=end)
 assert x.fully_repaid_on==end

def test_annual_transfer_is_not_payment_or_debt_forgiveness():
 x=m.position(debt(),(event(1,'annual_transfer',p='100',f='100'),),as_of=DAY)
 assert x.principal_outstanding==D('100') and x.penalty_outstanding==D('100') and x.fully_repaid_on is None

def test_actual_personal_payment_after_annual_transfer_counts_once():
 x=m.position(debt(),(event(1,'annual_transfer',p='100',f='100'),event(2,'taxpayer_payment',p='100',f='100',on=date(2027,1,10))),as_of=date(2027,1,10))
 assert x.principal_collected==D('100') and x.fully_repaid_on==date(2027,1,10)

def test_reversal_reopens_debt_and_invalidates_full_payment_date():
 x=m.position(debt(),(event(1,p='100',f='100'),event(2,'reversal',p='100',f='100',on=date(2026,12,9),rev=1)),as_of=date(2026,12,9))
 assert x.fully_repaid_on is None and x.principal_outstanding==D('100') and not x.active_event_ids

def test_reversal_does_not_rewrite_earlier_asof():
 x=m.position(debt(),(event(1,p='100',f='100'),event(2,'reversal',p='100',f='100',on=date(2026,12,9),rev=1)),as_of=DAY)
 assert x.fully_repaid_on==DAY and x.active_event_ids==(1,)

@pytest.mark.parametrize('rows',[(event(1,p='101'),),(event(1,p='10'),event(1,p='10')),(event(1,'reversal',p='10',rev=99),),(event(1,p='10'),event(2,'reversal',p='9',rev=1))])
def test_invalid_collection_history_rejected(rows):
 with pytest.raises(m.RecoveryError):m.position(debt(),rows,as_of=DAY)

def test_reclassified_principal_collection_does_not_accrue_pit_again():
 d=debt(m.RecoveryKind.RECALCULATION)
 x=m.plan_collection(company_id=1,employee_id=1,debt=d,remaining=m.position(d,(),as_of=DAY),income=income(),principal=D('100'),penalty=D('0'))
 assert x.cash_after==D('400') and x.additional_cash_reduction==D('100')

def test_legal_limit_leaves_uncollected_reclassification_payable():
 d=debt(m.RecoveryKind.RECALCULATION)
 x=m.plan_collection(company_id=1,employee_id=1,debt=d,remaining=m.position(d,(),as_of=DAY),income=income(reviewed_total_collection_ceiling=D('20')),principal=D('20'),penalty=D('0'))
 assert x.cash_after==D('480')
 assert m.position(d,(event(1,p='20'),),as_of=DAY).principal_outstanding==D('80')

def test_full_recovery_can_be_zero_cash_without_fabricated_bank_payment():
 d=debt();x=m.plan_collection(company_id=1,employee_id=1,debt=d,remaining=m.position(d,(),as_of=DAY),income=income(native_net_before_recovery=D('200')),principal=D('100'),penalty=D('100'))
 assert x.zero_cash and x.cash_after==D('0')

@pytest.mark.parametrize('values',[dict(reviewed_total_collection_ceiling=D('50')),dict(native_net_before_recovery=D('50')),dict(protected_or_non_taxable_net=D('450')),dict(competing_withholdings=D('450')),dict(already_reserved=D('450')),dict(employee_id=2),dict(limit_authority_sha256='unreviewed')])
def test_collection_cannot_bypass_income_cap_protected_income_competing_claims(values):
 d=debt()
 with pytest.raises(m.RecoveryError):m.plan_collection(company_id=1,employee_id=1,debt=d,remaining=m.position(d,(),as_of=DAY),income=income(**values),principal=D('100'),penalty=D('0'))

def test_restoration_is_next_month_including_year_boundary():
 assert restore((proof(),)).eligible_from==date(2027,1,1)

def test_all_employers_must_have_actual_full_repayment():
 assert restore((proof('ours'),proof('other',date(2026,12,11))),keys=('other','ours')).fully_repaid_on==date(2026,12,11)

@pytest.mark.parametrize('proofs,keys',[((),('ours',)),((proof(),),('ours','other')),((proof(),proof()),('ours',)),((replace(proof(),penalty_paid=D('99')),),('ours',)),((replace(proof(),employee_subject_sha256='b'*64),),('ours',)),((replace(proof(),violation_ids=('v2',)),),('ours',)),((replace(proof(),independent_review_sha256=''),),('ours',)),((replace(proof(),fully_repaid_on=None),),('ours',))])
def test_incomplete_false_or_unrelated_restoration_proof_rejected(proofs,keys):
 with pytest.raises(m.RecoveryError):restore(proofs,keys)

@pytest.mark.parametrize('bad',[D('NaN'),D('Infinity'),D('-1'),D('0.001'),1.0,True])
def test_money_cannot_silently_round_or_accept_nonfinite_float(bad):
 with pytest.raises(m.RecoveryError):m.money(bad)


def test_zero_liability_employer_requires_statement_without_fake_payment():
 no_debt=replace(proof('other'),principal=D(0),penalty=D(0),principal_paid=D(0),penalty_paid=D(0),fully_repaid_on=None)
 assert restore((proof(),no_debt),keys=('ours','other')).fully_repaid_on==proof().fully_repaid_on
 with pytest.raises(m.RecoveryError):restore((proof(),replace(no_debt,fully_repaid_on=DAY)),keys=('ours','other'))
