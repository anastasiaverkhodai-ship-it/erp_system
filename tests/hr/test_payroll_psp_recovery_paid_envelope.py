"""Versioned allocation proof keeps debt attribution distinct from cash/PIT."""
from copy import deepcopy
from types import SimpleNamespace
import pytest
from app.services.payroll_paid_income_calculation import PaidIncomeError
from app.services.payroll_paid_income_components import component_evidence
from app.services.payroll_psp_recovery_paid_plan import recovery_paid_residual
from app.services.payroll_psp_recovery_paid_service import recovery_allocation_from_body
from app.services.payroll_psp_recovery_paid_source import debt_earning_target
from app.services.payroll_tax_policy_correction_source import source_hash


def envelope():
 source=dict(company_id=1,employment_contract_id=2,calculation_id=3,calculation_line_id=4,
  accrual_month='2026-09',income_type='salary',funding='employer',provenance={},gross='4000.00')
 components=component_evidence(sources=[source],previous=[],gross='4000')
 monthly=dict(gross='4000.00',pit='720.00',levy='200.00',reclassified_principal='299.52')
 result=recovery_paid_residual(**monthly,previous=[],principal='100',penalty='0',same_income=True,cash='3279.52')
 proof=dict(schema='psp-recovery-paid-source-v1',company_id=1,calculation_id=3,accrual_month='2026-09',
  debt_target=dict(same_income=True),monthly_source=monthly,previous_allocations=[],component_evidence=components,result=result)
 event=dict(paid_income=proof,payload=dict(principal='100',penalty='0',collection_date='2026-09-30'),plan=dict(cash_after='3279.52'),
  income=dict(statutory=dict(id=7),tax_lines=[dict(id=8),dict(id=9)]))
 body=dict(schema='PAYROLL_PAID_INCOME_V2',policy='REVIEWED_RECOVERY_FINAL_RESIDUAL_V1',tax_remittance_inferred=False,
  company_id=1,payment_id=5,journal_id=6,calculation_id=3,statutory_result_id=7,statutory_line_ids=[8,9],
  recovery_paid_source=proof,recovery_event_source=event,recovery_event_source_sha256=source_hash(event),
  allocation=result['allocation'],monthly_source=monthly,component_evidence=components,cash='3279.52',non_tax_withheld='0.00',
  payment_date='2026-09-30',accrual_month='2026-09')
 return body,SimpleNamespace(company_id=1,payroll_disbursement_id=5,journal_entry_id=6)


def test_original_attribution_and_current_cash_proof_remain_separate():
 body,record=envelope();assert recovery_allocation_from_body(body,record)==body
 assert body['allocation']['pit']=='520.48'
 assert body['recovery_paid_source']['result']['baseline_pit_attribution']=='420.48'
 assert body['recovery_event_source']['payload']['principal']=='100'


@pytest.mark.parametrize('field,value',[('cash','3279.53'),('non_tax_withheld','1'),('calculation_id',30),
 ('statutory_result_id',70),('statutory_line_ids',[8,10]),('payment_date','2026-10-01'),('accrual_month','2026-10'),
 ('tax_remittance_inferred',True),('policy','PROSPECTIVE_REMAINING_NET_SHARE_V1')])
def test_rehashed_envelope_does_not_change_frozen_event_facts(field,value):
 body,record=envelope();body[field]=value
 with pytest.raises(PaidIncomeError):recovery_allocation_from_body(body,record)


def test_exact_old_debt_target_follows_financial_lineage_not_employee_or_month_guess():
 case=SimpleNamespace(id=1,principal_amount='299.52',payload={'actual_withholding_evidence_ids':[17]},source_snapshot={'members':[
  {'request':{'payroll_period_id':6},'revisions':[{'id':7,'original_calculation_id':8,'replacement_calculation_id':9,
   'original_financial':{'personal_income_tax':'420.48'},'replacement_financial':{'personal_income_tax':'720'}}]}]})
 review=SimpleNamespace(id=2)
 assert debt_earning_target(case,review,(10,9,8))['same_income'] is True
 assert debt_earning_target(case,review,(11,))['same_income'] is False
 assert debt_earning_target(case,review,(11,))['actual_withholding_evidence_ids']==[17]
 case.source_snapshot['members'].append(deepcopy(case.source_snapshot['members'][0]))
 with pytest.raises(PaidIncomeError,match='Multi-target'):debt_earning_target(case,review,(10,9,8))
