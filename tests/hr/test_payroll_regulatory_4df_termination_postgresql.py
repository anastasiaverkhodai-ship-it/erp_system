"""Real termination/order, frozen payroll, posted reversal and late re-payment."""
import os
from datetime import date
from decimal import Decimal as D
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from test_employee_foundation import employee_engine
from test_payroll_leave_final_settlement_postgresql import test_termination_compensation_flows_once_through_payroll_and_payment as termination_flow
from app.models.accounting_period import AccountingPeriod
from app.models.employment_event import EmploymentEvent
from app.models.payroll import PayrollCalculation
from app.models.payroll_disbursement import PayrollDisbursement
from app.models.payroll_paid_income import PayrollPaidIncome
from app.services.employee_service import update_employee
from app.services.payroll_disbursement_service import create_payroll_disbursement,generate_and_post_payroll_disbursement_journal,reverse_payroll_disbursement_journal
from app.services.payroll_regulatory_4df_termination_proof import load_prior_termination_payment_proof,PriorTerminationProofError
from app.services.payroll_regulatory_form_fields import map_review_row,FormFieldError
from app.services.payroll_tax_policy_correction_source import snapshot_row

pytestmark=[pytest.mark.asyncio,pytest.mark.skipif(os.getenv('RUN_POSTGRES_E2E')!='1',reason='Disposable PostgreSQL required')]


async def test_real_prior_dismissal_requires_live_payment_and_read_preserves_history(employee_engine):
    async def identity(db,company,actor,contract,account):
        await update_employee(db,company_id=company,employee_id=contract.employee_id,tax_number='0012345678',
            fields_set={'tax_number'},changed_by=actor)
    await termination_flow(employee_engine,False,before_compensation=identity)
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        calc=(await db.scalars(select(PayrollCalculation))).one()
        original=(await db.scalars(select(PayrollDisbursement))).one()
        ending=(await db.scalars(select(EmploymentEvent).where(EmploymentEvent.event_type=='termination'))).one()
        original_snapshots={row.id:row.snapshot_json for row in (await db.scalars(select(PayrollPaidIncome))).all()}
        event_before=snapshot_row(ending);calc_before=snapshot_row(calc)
        actor=original.created_by
        await reverse_payroll_disbursement_journal(db,company_id=calc.company_id,payroll_disbursement_id=original.id,
            reversal_date=date(2026,9,30),reversed_by=actor)
        db.add(AccountingPeriod(company_id=calc.company_id,year=2026,month=11,start_date=date(2026,11,1),
            end_date=date(2026,11,30),status='open',is_locked=False));await db.flush()
        late=await create_payroll_disbursement(db,company_id=calc.company_id,payroll_calculation_id=calc.id,
            bank_account_id=original.bank_account_id,payment_date=date(2026,11,20),created_by=actor,
            request_key='SYNTHETIC-LATE-AFTER-DISMISSAL')
        await generate_and_post_payroll_disbursement_journal(db,company_id=calc.company_id,
            payroll_disbursement_id=late.id,created_by=actor)
        await db.commit()
        args=dict(company_id=calc.company_id,employee_id=original.employee_id,
            employment_contract_id=calc.employment_contract_id,calculation_ids=[calc.id],reporting_month='2026-11')
        p=await load_prior_termination_payment_proof(db,**args)
        assert p.termination_date==date(2026,9,30) and p.payment_ids==(late.id,)
        assert p.gross_paid==D('23700') and p.gross_paid!=late.amount
        values=dict(taxpayer_identity='0012345678',income_code='101',termination_date='2026-09-30',
            gross_accrued='0.00',gross_paid=str(p.gross_paid),pit_accrued='0.00',pit_remitted='0.00',
            levy_accrued='0.00',levy_remitted='0.00')
        mapped=map_review_row('4df',values,reporting_month='2026-11',source_company_id=calc.company_id,
            prior_termination_proof=p)
        assert mapped['xml_fields']['T1RXXXXG07D']=='30092026'
        # Only the date proof is claimed here; tax remittance/identity mapping
        # values above remain separate candidate input and are not approved.
        assert mapped['statutory_mapping_approved'] is False
        for patch in (dict(company_id=calc.company_id+999999),dict(employee_id=original.employee_id+999999),
                      dict(reporting_month='2026-10'),dict(calculation_ids=[calc.id+999999])):
            with pytest.raises(PriorTerminationProofError):await load_prior_termination_payment_proof(db,**{**args,**patch})
        assert p==await load_prior_termination_payment_proof(db,**args)
        assert snapshot_row(ending)==event_before and snapshot_row(calc)==calc_before
        for key,value in original_snapshots.items():
            assert (await db.get(PayrollPaidIncome,key)).snapshot_json==value
        assert not db.new and not db.dirty and not db.deleted
        await reverse_payroll_disbursement_journal(db,company_id=calc.company_id,payroll_disbursement_id=late.id,
            reversal_date=date(2026,11,20),reversed_by=actor)
        await db.commit()
        with pytest.raises(PriorTerminationProofError,match='payment in the report month'):
            await load_prior_termination_payment_proof(db,**args)
        assert snapshot_row(ending)==event_before and snapshot_row(calc)==calc_before
