"""Real zero-income recall and raw-SQL rejection; all data is SYNTHETIC."""
import json
import os
from copy import deepcopy
from datetime import date
from decimal import Decimal as D

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from test_employee_foundation import employee_engine
from test_payroll_tax_policy_corrections_postgresql import tax_engine, _install_guard_migration, _rows, HISTORY_MODELS
from test_payroll_psp_claims_postgresql import psp_engine
from test_payroll_psp_monthly_postgresql import seed_month, assess
from test_payroll_leave_correction_financial_postgresql import setup
from app.models.payroll import PayrollCalculation, PayrollCalculationLine
from app.models.payroll_psp import PayrollPSPMonthlyDecision as Decision, PayrollCalculationPSPBinding as Binding
from app.models.payroll_sick_correction_application import PayrollSickPayrollRevision as Revision
from app.models.payroll_statutory import PayrollStatutoryResult as Result, PayrollStatutoryResultLine as TaxLine
from app.schemas.payroll_leave_correction import LeaveCorrectionRequestCreate
from app.services.payroll_disbursement_service import create_payroll_disbursement, generate_and_post_payroll_disbursement_journal
from app.services.payroll_leave_correction_service import request_leave_correction, apply_leave_correction
from app.services.payroll_statutory_service import calculate_payroll_statutory_result
from app.services.payroll_tax_policy_correction_source import canonical, snapshot_row, source_hash

pytestmark=[pytest.mark.asyncio,pytest.mark.skipif(os.getenv('RUN_POSTGRES_E2E')!='1',reason='Disposable PostgreSQL required')]


async def test_paid_full_recall_retains_zero_member_without_invented_pit_source(psp_engine):
    await _install_guard_migration(psp_engine,'13d4a7b8c064_leave_financial_corrections.py')
    async with AsyncSession(psp_engine,expire_on_commit=False) as db:
        company,actor,reviewer,vacation,original,bank,_=await setup(db)
        payout=await create_payroll_disbursement(db,company_id=company.id,payroll_calculation_id=original.id,
            bank_account_id=bank.id,payment_date=date(2026,9,30),created_by=actor.id,request_key='SYNTHETIC-PAID')
        await generate_and_post_payroll_disbursement_journal(db,company_id=company.id,
            payroll_disbursement_id=payout.id,created_by=actor.id)
        await db.commit()
        before=await _rows(db,company.id,HISTORY_MODELS+(Decision,Binding))
        command=LeaveCorrectionRequestCreate(target_kind='vacation',target_id=vacation.id,
            correction_date=date(2026,10,28),request_key='SYNTHETIC-FULL-RECALL',
            reason='SYNTHETIC documented industrial-accident recall',order_reference='SYNTHETIC order 123',
            consent_reference='SYNTHETIC signed consent',
            annual_continuity_reference='SYNTHETIC approved uninterrupted 14-day annual part',
            operation='recall',effective_date=date(2026,9,1),recall_ground='industrial_accident',
            retained_ranges=[],transferred_ranges=[])
        request=await request_leave_correction(db,company_id=company.id,actor_id=actor.id,data=command)
        application=await apply_leave_correction(db,company_id=company.id,request_id=request.id,actor_id=reviewer.id)
        await db.commit() # Executes real deferred PSP and financial guards.
        replacement=await db.get(PayrollCalculation,application.payroll_calculation_ids[0])
        result=await db.scalar(select(Result).where(Result.company_id==company.id,Result.payroll_calculation_id==replacement.id))
        binding=await db.scalar(select(Binding).where(Binding.company_id==company.id,Binding.calculation_id==replacement.id))
        decision=await db.get(Decision,binding.decision_id)
        assert replacement.gross_amount==result.gross_amount==result.net_amount==0
        assert result.employee_withholding_amount==result.employer_contribution_amount==0
        assert decision.source_snapshot['calculation_ids']==[replacement.id]
        assert decision.source_snapshot['incomes']==decision.decision['allocations']==[]
        assert D(decision.decision['entitlement']['applied'])==0
        assert await db.scalar(select(PayrollCalculationLine.id).where(PayrollCalculationLine.payroll_calculation_id==replacement.id)) is None
        assert await db.scalar(select(TaxLine.id).where(TaxLine.payroll_statutory_result_id==result.id)) is None
        revision=await db.scalar(select(Revision).where(Revision.company_id==company.id,Revision.application_id==application.id))
        assert revision.net_delta==D('-770') and revision.journal_entry_id is not None
        after=await _rows(db,company.id,HISTORY_MODELS+(Decision,Binding))
        for table,rows in before.items():
            assert all(row in after[table] for row in rows),table
        assert (await calculate_payroll_statutory_result(db,company_id=company.id,
            payroll_calculation_id=replacement.id,actor_user_id=reviewer.id)).id==result.id
        assert (await apply_leave_correction(db,company_id=company.id,request_id=request.id,actor_id=reviewer.id)).id==application.id


async def test_sql_rejects_empty_pit_allocation_for_actual_earning(psp_engine):
    async with AsyncSession(psp_engine,expire_on_commit=False) as db:
        case=await seed_month(db)
        await assess(db,case,case.calculations[0]);await db.commit()
        decision=await db.scalar(select(Decision).where(Decision.company_id==case.company.id))
        forged=deepcopy(snapshot_row(decision));forged['decision']['allocations']=[]
        forged['decision']['entitlement']['applied']='0'
        forged['decision_sha256']=source_hash(forged['decision'])
        with pytest.raises(DBAPIError,match='cover all native earning members'):
            async with db.begin_nested():
                await db.execute(text('SELECT erp_psp_allocations_check(jsonb_populate_record(NULL::payroll_psp_monthly_decisions,CAST(:row AS jsonb)))'),
                    {'row':json.dumps(canonical(forged))})


async def test_sql_rejects_fresh_header_without_any_monthly_binding(psp_engine):
    async with AsyncSession(psp_engine,expire_on_commit=False) as db:
        case=await seed_month(db,claim=False)
        with pytest.raises(DBAPIError,match='no monthly source decision'):
            async with db.begin_nested():
                fake=Result(company_id=case.company.id,payroll_calculation_id=case.calculations[0].id,
                    currency_code='UAH',gross_amount=4000,employee_withholding_amount=0,
                    employer_contribution_amount=0,net_amount=4000,calculated_by=case.creator.id)
                db.add(fake);await db.flush()
                await db.execute(text('SET CONSTRAINTS ALL IMMEDIATE'))
        assert await db.scalar(select(Result.id).where(Result.company_id==case.company.id)) is None
