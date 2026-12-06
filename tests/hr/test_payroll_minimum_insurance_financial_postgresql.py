"""Synthetic minimum-basis cases through real accounting and financial review."""
import os
from datetime import date
from decimal import Decimal as D
import pytest
from sqlalchemy import select,text
from sqlalchemy.ext.asyncio import AsyncSession
from test_employee_foundation import employee_engine
from test_payroll_insurance_funding import setup,receipt,request
from app.models.employee import Employee
from app.models.payroll import PayrollCalculationLine
from app.models.payroll_sick_leave import PayrollSickLeaveCalculation
from app.services.payroll_insurance_funding_service import register_insurance_funding,InsuranceFundingError
from app.services.payroll_regulatory_d1_review_projection import build_verified_d1_review
from app.services.payroll_regulatory_readiness_service import payroll_regulatory_readiness
from app.services.payroll_regulatory_source_reconciliation import reconcile_regulatory_sources
from app.services.payroll_regulatory_persisted_source_verifier import verify_persisted_payroll_sources
from app.services.payroll_disbursement_service import create_payroll_disbursement,generate_and_post_payroll_disbursement_journal
from app.services.accounting_reversal import reverse_journal_entry,AccountingReversalError
pytestmark=[pytest.mark.asyncio,pytest.mark.skipif(os.getenv('RUN_POSTGRES_E2E')!='1',reason='Isolated PostgreSQL required')]

@pytest.mark.parametrize('external,child',[(False,False),(False,True),(True,False),(True,True)])
async def test_minimum_basis_accounting_funding_payment_and_financial_sources(employee_engine,external,child):
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        company,user,contract,calc,accrual,accounts,bank=await setup(db,minimum_salary=True,external=external,child_care=child)
        company_id=company.id
        employee=await db.get(Employee,contract.employee_id)
        employee.tax_number='1234567890';employee.payment_iban='UA213223130000026007233566001';await db.flush()
        line=await db.scalar(select(PayrollCalculationLine).where(PayrollCalculationLine.payroll_calculation_id==calc.id,
            PayrollCalculationLine.line_type=='sick_pay'))
        sick=await db.get(PayrollSickLeaveCalculation,line.source_sick_leave_calculation_id)
        assert sick.sick_pay_amount==line.amount==D('2840.70')
        assert sick.insurance_assessment['basis_method']=='documented_no_earnings_minimum_wage'
        financed=D('2840.70') if child else D('1420.35')
        assert sum(x.debit for x in accrual.lines if x.account_id==accounts['378'])==financed
        assert sum(x.debit for x in accrual.lines)==sum(x.credit for x in accrual.lines)==D('15665.65')
        args=dict(company_id=company.id,payroll_period_id=calc.payroll_period_id)
        d1=await build_verified_d1_review(db,**args)
        assert D(d1['gross_total'])==D('12840.70')
        assert D(d1['employer_contribution_total'])==D('2824.95')
        assert d1['official_statutory_generation']=='BLOCKED'
        for kind in ('d1','4df'):
            readiness=await payroll_regulatory_readiness(db,**args,report_kind=kind)
            assert (await verify_persisted_payroll_sources(db,**args,readiness=readiness))['verified']
            totals=reconcile_regulatory_sources(readiness)
            assert (totals.gross,totals.pit,totals.military_levy,totals.usc,totals.net)==(
                D('12840.70'),D('2311.33'),D('642.04'),D('2824.95'),D('9887.33'))
        journal=await receipt(db,company,user,accounts,bank,financed)
        data=request(journal,bank,calc,financed,'minimum-funded')
        funding=await register_insurance_funding(db,company_id=company.id,data=data,created_by=user.id)
        assert (await register_insurance_funding(db,company_id=company.id,data=data,created_by=user.id)).id==funding.id
        excess=await receipt(db,company,user,accounts,bank,D('0.01'))
        with pytest.raises(InsuranceFundingError,match='exceeds'):
            await register_insurance_funding(db,company_id=company.id,data=request(excess,bank,calc,D('0.01'),'excess'),created_by=user.id)
        await reverse_journal_entry(db,company.id,excess.id,date(2026,9,30),user.id)
        payout=await create_payroll_disbursement(db,company_id=company.id,payroll_calculation_id=calc.id,
            bank_account_id=bank.id,payment_date=date(2026,9,30),created_by=user.id,amount=D('100'),request_key='minimum-partial')
        posted=await generate_and_post_payroll_disbursement_journal(db,company_id=company.id,payroll_disbursement_id=payout.id,created_by=user.id)
        assert (await generate_and_post_payroll_disbursement_journal(db,company_id=company.id,payroll_disbursement_id=payout.id,created_by=user.id)).id==posted.id
        with pytest.raises(AccountingReversalError,match='dependent payroll payouts'):
            await reverse_journal_entry(db,company.id,journal.id,date(2026,9,30),user.id)
        await db.rollback()
        assert await db.scalar(text('SELECT count(*) FROM companies WHERE id=:id'),{'id':company_id})==0
