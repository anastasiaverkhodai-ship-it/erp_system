"""Actual V2 earning/tax evidence: root runs serially on isolated PostgreSQL."""
from copy import deepcopy
from decimal import Decimal as D
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.exc import DBAPIError
from app.models.payroll_psp_recovery import PayrollPSPRecoveryEvent as Event
from app.models.payroll_paid_income import PayrollPaidIncome
from app.services.payroll_paid_income_service import allocation_from_record,read_paid_income
from app.services.payroll_psp_recovery_paid_plan import recovery_paid_residual
from test_employee_foundation import employee_engine
from test_payroll_tax_policy_corrections_postgresql import tax_engine
from test_payroll_psp_claims_postgresql import psp_engine
from test_payroll_income_classification_postgresql import classification_engine,minimum_month_engine
from test_payroll_psp_recovery_postgresql import recovery_engine,seed_recovery,collect,ON

pytestmark=pytest.mark.asyncio

async def paid(db,event):
 record=await db.scalar(select(PayrollPaidIncome).where(PayrollPaidIncome.company_id==event.company_id,
  PayrollPaidIncome.payroll_disbursement_id==event.disbursement_id))
 assert record is not None
 return allocation_from_record(record)

async def test_partial_actual_recovery_retains_original_pit_and_uncollected_debt(recovery_engine):
 async with AsyncSession(recovery_engine,expire_on_commit=False) as db:
  c=await seed_recovery(db,percentage='5');event=await collect(db,c,'100');await db.commit();body=await paid(db,event)
  assert body['schema']=='PAYROLL_PAID_INCOME_V2'
  assert body['allocation']==dict(gross='4000.00',pit='520.48',levy='200.00',net='3279.52')
  source=body['recovery_paid_source']
  assert source['result']['baseline_pit_attribution']=='420.48'
  assert source['debt_target']['actual_withholding_evidence_ids']==c.case.payload['actual_withholding_evidence_ids']
  assert source['debt_target']['same_income'] is True
  assert body['recovery_event_source_sha256']==event.source_sha256
  review=await read_paid_income(db,company_id=c.company.id,payroll_calculation_id=c.replacement.id)
  assert review['status']=='COMPLETE' and review['gross_paid_by_month']=={'2026-09':'4000.00'}
  assert review['budget_remittances_used_as_withholding'] is False

async def test_actual_prior_partial_payment_components_consumed_once(recovery_engine):
 async with AsyncSession(recovery_engine,expire_on_commit=False) as db:
  c=await seed_recovery(db,percentage='5',prior_cash='1000')
  old=await db.scalar(select(PayrollPaidIncome).where(PayrollPaidIncome.company_id==c.company.id));old_bytes=old.snapshot_json
  assert allocation_from_record(old)['schema']=='PAYROLL_PAID_INCOME_V1'
  event=await collect(db,c,'100');await db.commit();body=await paid(db,event)
  await db.refresh(old);assert old.snapshot_json==old_bytes
  prior=body['recovery_paid_source']['previous_allocations'];assert len(prior)==1
  assert D(prior[0]['allocation']['gross'])+D(body['allocation']['gross'])==D('4000')
  assert D(prior[0]['allocation']['pit'])+D(body['allocation']['pit'])==D('520.48')
  assert body['cash']=='2279.52'
  lineage=body['recovery_paid_source']['previous_sources'][0]['lineage']
  assert lineage and all(row['original_calculation_id']!=row['current_calculation_id'] for row in lineage)
  review=await read_paid_income(db,company_id=c.company.id,payroll_calculation_id=c.replacement.id)
  assert len(review['rows'])==2 and review['gross_paid_by_month']=={'2026-09':'4000.00'}
  from app.services.payroll_paid_income_service import project_paid_income_month
  month=await project_paid_income_month(db,company_id=c.company.id,reporting_month='2026-09')
  assert month['verified_gross_paid_total']=='4000.00' and len(month['rows'])==2

async def test_penalty_is_separate_from_pit(recovery_engine):
 async with AsyncSession(recovery_engine,expire_on_commit=False) as db:
  c=await seed_recovery(db,violation=True);event=await collect(db,c,'299.52','299.52');await db.commit();body=await paid(db,event)
  assert body['allocation']['pit']=='720.00' and body['allocation']['net']=='3080.00'
  assert body['cash']=='2780.48' and body['recovery_paid_source']['result']['settlement']['recovery_penalty']=='299.52'

async def test_zero_cash_retains_residual_gross_without_a_fake_payment(recovery_engine):
 async with AsyncSession(recovery_engine,expire_on_commit=False) as db:
  c=await seed_recovery(db,percentage='100',prior_cash='3080');event=await collect(db,c,'299.52',cash=False);await db.commit()
  assert event.disbursement_id is None
  assert event.source_snapshot['paid_income']['result']['allocation']['gross']=='354.52'
  review=await read_paid_income(db,company_id=c.company.id,payroll_calculation_id=c.replacement.id)
  assert sum((D(row['gross_paid']) for row in review['rows']),D(0))==D('4000')
  assert any(row['source']=='recovery_zero_cash' for row in review['rows'])
  assert review['official_form_approved'] is False

async def test_old_income_collection_from_new_salary_never_increases_new_pit(recovery_engine):
 from test_payroll_psp_recovery_postgresql import test_already_paid_prior_income_recovery_uses_genuine_next_income_once
 await test_already_paid_prior_income_recovery_uses_genuine_next_income_once(recovery_engine)
 async with AsyncSession(recovery_engine,expire_on_commit=False) as db:
  event=await db.scalar(select(Event).where(Event.request_key=='SYNTHETIC-NEXT-INCOME'))
  assert event is not None;body=await paid(db,event)
  assert body['allocation']==dict(gross='4000.00',pit='720.00',levy='200.00',net='3080.00')
  assert body['recovery_paid_source']['debt_target']['same_income'] is False
  assert body['recovery_paid_source']['result']['settlement']['recovery_other_income_principal']=='299.52'
  assert body['cash']=='2780.48'

@pytest.mark.parametrize('forgery',['foreign_attribution','omitted_prior','substituted_old_record'])
async def test_direct_native_guard_rejects_rehashed_false_paid_sources(recovery_engine,monkeypatch,forgery):
 import app.services.payroll_psp_recovery_paid_source as sources
 original=sources.capture_recovery_paid_source
 async with AsyncSession(recovery_engine,expire_on_commit=False) as db:
  c=await seed_recovery(db,percentage='5',prior_cash='1000' if forgery!='foreign_attribution' else None)
  async def forged(*args,**kwargs):
   proof=deepcopy(await original(*args,**kwargs));plan=kwargs['plan']
   if forgery=='foreign_attribution':
    proof['debt_target']['same_income']=False
    proof['result']=recovery_paid_residual(**proof['monthly_source'],previous=proof['previous_allocations'],principal=plan.principal,penalty=plan.penalty,same_income=False,cash=plan.cash_after)
   elif forgery=='omitted_prior':
    proof['previous_sources']=[]
   else:
    proof['previous_sources'][0]['paid_income_record']['snapshot_json']='{"body":{},"sha256":"'+('0'*64)+'"}'
   return proof
  monkeypatch.setattr(sources,'capture_recovery_paid_source',forged)
  with pytest.raises(DBAPIError,match='original earning debt|omitted|substituted|prior paid-income'):
   await collect(db,c,'100')
  await db.rollback()


@pytest.mark.parametrize('prior_cash,violation',[(None,True),('1000',False)])
async def test_reversed_v2_is_retained_but_never_counted_as_active_paid_income(recovery_engine,prior_cash,violation):
 from app.services.payroll_psp_recovery_reversal import reverse_recovery_event
 from app.schemas.payroll_psp_recovery import RecoveryReversalCreate
 from app.services.payroll_paid_income_service import validate_live_paid_income,project_paid_income_month
 from app.models.payroll import PayrollPeriod
 from test_payroll_psp_recovery_postgresql import evidence
 async with AsyncSession(recovery_engine,expire_on_commit=False) as db:
  c=await seed_recovery(db,violation=violation,prior_cash=prior_cash)
  event=await collect(db,c,'299.52' if violation else '100','299.52' if violation else '0');await db.commit()
  record=await db.scalar(select(PayrollPaidIncome).where(PayrollPaidIncome.company_id==c.company.id,PayrollPaidIncome.payroll_disbursement_id==event.disbursement_id))
  raw=record.snapshot_json;body=allocation_from_record(record)
  ev=await evidence(db,c,'event_reversal',facts=dict(event_id=event.id,reversed_on=ON,original_source_sha256=event.source_sha256,actual_reversal_reference='SYNTHETIC genuine complete actual reversal source'))
  await reverse_recovery_event(db,company_id=c.company.id,case_id=c.case.id,data=RecoveryReversalCreate(evidence_id=ev.id,request_key='SYNTHETIC-PAID-V2-REVERSAL'),actor_id=c.reviewer.id);await db.commit()
  await db.refresh(record);assert record.snapshot_json==raw and allocation_from_record(record)==body
  period=await db.get(PayrollPeriod,c.replacement.payroll_period_id)
  with pytest.raises(ValueError,match='active actual'):
   await validate_live_paid_income(db,company_id=c.company.id,calculation=c.replacement,period=period,record=record,body=body)
  read=await read_paid_income(db,company_id=c.company.id,payroll_calculation_id=c.replacement.id)
  assert not any(row['source']=='payment' and row['source_ids']==[event.disbursement_id] for row in read['rows'])
  assert len(read['rows'])==(1 if prior_cash else 0)
  month=await project_paid_income_month(db,company_id=c.company.id,reporting_month='2026-09')
  assert len(month['rows'])==(1 if prior_cash else 0)
  expected=sum((D(row['gross_paid']) for row in read['rows']),D(0))
  assert D(month['verified_gross_paid_total'])==expected
