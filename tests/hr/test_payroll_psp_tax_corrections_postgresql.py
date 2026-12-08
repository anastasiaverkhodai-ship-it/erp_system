"""Paid native PSP v2 corrections preserve bank settlement and old sources."""
import os
from datetime import date
from decimal import Decimal as D
from uuid import uuid4
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from test_employee_foundation import employee_engine
from test_payroll_tax_policy_corrections_postgresql import tax_engine, _rows, _retained, HISTORY_MODELS
from test_payroll_psp_claims_postgresql import psp_engine, doc, register_claim, approve
from test_payroll_psp_monthly_postgresql import seed_month, assess
from app.models.account import Account
from app.models.accounting_period import AccountingPeriod
from app.models.bank_account import BankAccount
from app.models.journal_entry import JournalEntry
from app.models.payroll_psp import PayrollPSPMonthlyDecision as Decision, PayrollCalculationPSPBinding as Binding
from app.models.payroll_statutory import PayrollStatutoryResult as Result, PayrollStatutoryResultLine as Line
from app.models.payroll_sick_correction_application import PayrollSickPayrollRevision as Revision, PayrollSickCorrectionApplication as Application
from app.schemas.payroll_tax_policy_correction import TaxPolicyCorrectionCreate
from app.services.payroll_tax_policy_correction_service import request_tax_policy_correction, apply_tax_policy_correction
from app.services.payroll_tax_policy_correction_source import TaxPolicyCorrectionError
from app.services.payroll_accounting_service import generate_and_post_payroll_journal_entry
from app.services.payroll_disbursement_service import create_payroll_disbursement, generate_and_post_payroll_disbursement_journal
from app.services.payroll_sick_settlement_service import sick_settlement_summary

pytestmark=[pytest.mark.asyncio,pytest.mark.skipif(os.getenv('RUN_POSTGRES_E2E')!='1',reason='Disposable PostgreSQL required')]
CORRECTION=date(2026,10,28)


async def financial_setup(db,case,*,paid):
    case.employee.payment_iban='UA213223130000026007233566001'
    accounts={}
    for code in ('92','94','378','66','64','65','311'):
        kind='expense' if code in ('92','94') else 'asset' if code in ('378','311') else 'liability'
        account=Account(company_id=case.company.id,code=code,name='SYNTHETIC native PSP '+code,account_type=kind,
            normal_balance='credit' if kind=='liability' else 'debit',is_postable=True,is_system=True,is_active=True)
        db.add(account);await db.flush();accounts[code]=account.id
    for month,end in ((9,30),(10,31)):
        db.add(AccountingPeriod(company_id=case.company.id,year=2026,month=month,start_date=date(2026,month,1),
            end_date=date(2026,month,end),status='open',is_locked=False))
    bank=BankAccount(company_id=case.company.id,name='SYNTHETIC PSP Bank',account_number=uuid4().hex,
        currency_code='UAH',accounting_account_id=accounts['311'],is_active=True)
    db.add(bank);await db.flush();case.results=[];case.payments=[]
    for calc in case.calculations:
        result=await assess(db,case,calc);case.results.append(result)
        await generate_and_post_payroll_journal_entry(db,company_id=case.company.id,
            payroll_calculation_id=calc.id,created_by=case.creator.id)
        if paid:
            payment=await create_payroll_disbursement(db,company_id=case.company.id,payroll_calculation_id=calc.id,
                bank_account_id=bank.id,amount=result.net_amount,payment_date=date(2026,9,30),
                created_by=case.creator.id,request_key='SYNTHETIC-PSP-PAID-'+str(calc.id))
            await generate_and_post_payroll_disbursement_journal(db,company_id=case.company.id,
                payroll_disbursement_id=payment.id,created_by=case.creator.id)
            case.payments.append(payment)
    await db.commit()


def change(case):
    return TaxPolicyCorrectionCreate(calculation_id=case.calculations[0].id,request_key='SYNTHETIC-NATIVE-PSP-USC',
        reason='SYNTHETIC documented USC ceiling correction retaining native PSP',correction_date=CORRECTION,
        evidence_reference='SYNTHETIC independent USC ceiling document',evidence_date=date(2026,10,27),
        changes={'profiles':[],'rules':[dict(component='unified_social_contribution',employment_kind='primary',
            base_mode='gross',maximum_base_amount=D('3000'),rule_code='SYNTHETIC-USC-CEILING',rule_version='1',
            effective_from=date(2026,9,1),effective_to=date(2026,9,30),supersedes_id=None)]})


@pytest.mark.parametrize('paid',[False,True])
async def test_native_psp_survives_reviewed_usc_only_correction_and_preserves_payments(psp_engine,paid):
    async with AsyncSession(psp_engine,expire_on_commit=False) as db:
        case=await seed_month(db);await financial_setup(db,case,paid=paid)
        before=await _rows(db,case.company.id,(*HISTORY_MODELS,Decision,Binding))
        request=await request_tax_policy_correction(db,company_id=case.company.id,data=change(case),actor_id=case.creator.id)
        assert request.source_snapshot['schema']=='payroll-tax-policy-source-v2'
        assert request.source_snapshot['psp_claim_context']['entitlement_claim_id']==case.claim.id
        assert request.source_snapshot['calculations'][0]['psp_decision']['decision']['mode']=='AUTHORITATIVE_CLAIM'
        application=await apply_tax_policy_correction(db,company_id=case.company.id,request_id=request.id,actor_id=case.reviewer.id)
        await db.commit()
        result=await db.scalar(select(Result).where(Result.payroll_calculation_id==application.payroll_calculation_ids[0]))
        assert result.net_amount==case.results[0].net_amount==D('3379.52')
        assert result.employer_contribution_amount==D('660')
        pit=await db.scalar(select(Line).where(Line.payroll_statutory_result_id==result.id,Line.component=='personal_income_tax'))
        assert pit.benefit_amount_applied==D('1664') and pit.amount==D('420.48')
        decision=await db.get(Decision,pit.source_psp_decision_id)
        assert decision.source_snapshot['claim_selection']=={'mode':'reviewed_tax_policy','tax_policy_request_id':request.id}
        revision=await db.scalar(select(Revision).where(Revision.application_id==application.id))
        assert revision.net_delta==0 and revision.journal_entry_id is not None
        assert (await db.get(JournalEntry,revision.journal_entry_id)).status=='posted'
        after=await _rows(db,case.company.id,(*HISTORY_MODELS,Decision,Binding))
        assert all(all(row in after[table] for row in rows) for table,rows in before.items())
        state=await sick_settlement_summary(db,company_id=case.company.id,calculation_id=result.payroll_calculation_id,as_of=CORRECTION)
        assert state['employee_settled']==(D('3379.52') if paid else D(0))
        assert state['employee_due']==(D(0) if paid else D('3379.52'))
        assert state['employee_overpayment']==0
        assert (await apply_tax_policy_correction(db,company_id=case.company.id,request_id=request.id,actor_id=case.reviewer.id)).id==application.id


async def test_changed_native_claim_invalidates_unapplied_tax_review_request(psp_engine):
    async with AsyncSession(psp_engine,expire_on_commit=False) as db:
        case=await seed_month(db);await financial_setup(db,case,paid=True)
        request=await request_tax_policy_correction(db,company_id=case.company.id,data=change(case),actor_id=case.creator.id)
        await db.commit()
        application=await doc(db,case,received=date(2026,9,15))
        award=await doc(db,case,kind='qualified_award_book_or_competent_certificate',received=date(2026,9,15))
        later=await register_claim(db,case,application,parent=case.claim.id,kind='change',
            grounds=[dict(category='highest_awards',status='hero_ukraine',document_ids=[award.id])])
        await approve(db,case,later);await db.commit()
        before=await _rows(db,case.company.id,(*HISTORY_MODELS,Decision,Binding,Application))
        with pytest.raises(TaxPolicyCorrectionError,match='changed since the review request'):
            await apply_tax_policy_correction(db,company_id=case.company.id,request_id=request.id,actor_id=case.reviewer.id)
        assert before==await _rows(db,case.company.id,(*HISTORY_MODELS,Decision,Binding,Application))
