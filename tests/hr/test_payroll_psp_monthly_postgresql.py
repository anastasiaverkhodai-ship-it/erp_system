"""Native PSP monthly financial proof; all identities and documents SYNTHETIC."""
import os
from datetime import UTC, date, datetime
from decimal import Decimal as D
from sqlalchemy import select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
import pytest
from test_employee_foundation import employee_engine
from test_payroll_tax_policy_corrections_postgresql import tax_engine
from test_payroll_psp_claims_postgresql import psp_engine, setup_case, doc, register_claim, approve
from app.models.employee_salary_rate import EmployeeSalaryRate
from app.models.employment_contract import EmploymentContract
from app.models.payroll import PayrollInput, PayrollInputSalarySlice, PayrollPeriod, PayrollCalculationLine
from app.models.payroll_psp import PayrollPSPMonthlyDecision as Decision, PayrollCalculationPSPBinding as Binding
from app.models.payroll_statutory import PayrollStatutoryResult as Result, PayrollStatutoryResultLine as TaxLine, PayrollStatutoryComponent as Component
from app.services.payroll_calculation_service import calculate_payroll_input
from app.services.payroll_statutory_service import calculate_payroll_statutory_result, create_statutory_rate, PayrollStatutoryValidationError
from app.services.payroll_psp_monthly_service import monthly_source
from app.services.payroll_tax_policy_correction_source import snapshot_row, source_hash

pytestmark=[pytest.mark.asyncio,pytest.mark.skipif(os.getenv('RUN_POSTGRES_E2E')!='1',reason='Disposable PostgreSQL required')]
START,END=date(2026,9,1),date(2026,9,30)


async def seed_month(db, *, peers=False, claim=True, peer_hire=False):
    case=await setup_case(db)
    case.contract.employment_kind='primary'
    case.contract.work_arrangement='part_time'
    case.contracts=[case.contract]
    if peers:
        peer=EmploymentContract(company_id=case.company.id,employee_id=case.employee.id,
            contract_number='SYNTHETIC-PSP-PEER',contract_type='standard',employment_kind='internal_secondary',
            work_arrangement='part_time',start_date=START if peer_hire else date(2026,1,1),status='active',created_by=case.creator.id)
        db.add(peer);await db.flush();case.contracts.append(peer)
        if peer_hire:
            from app.services.employment_event_service import create_employment_event
            from test_employment_events import event
            case.hire = await create_employment_event(db, company_id=case.company.id,
                contract_id=peer.id, data=event('hire', START, 'SYNTHETIC-ARTIFACT-HIRE'),
                created_by=case.creator.id)
    period=PayrollPeriod(company_id=case.company.id,year=2026,month=9,start_date=START,end_date=END,
        status='draft',created_by=case.creator.id)
    db.add(period);await db.flush();case.period=period;inputs=[]
    for contract in case.contracts:
        minutes=960 if peers else 1920
        rate=EmployeeSalaryRate(company_id=case.company.id,employment_contract_id=contract.id,
            rate_type='monthly',amount=22000,currency_code='UAH',effective_from=contract.start_date if peer_hire else date(2026,1,1),created_by=case.creator.id)
        source=PayrollInput(company_id=case.company.id,payroll_period_id=period.id,employment_contract_id=contract.id,
            monthly_norm_minutes=10560,scheduled_minutes=minutes,worked_minutes=minutes,created_by=case.creator.id)
        db.add_all([rate,source]);await db.flush()
        db.add(PayrollInputSalarySlice(company_id=case.company.id,payroll_input_id=source.id,salary_rate_id=rate.id,
            salary_rate_type='monthly',salary_rate_amount=22000,currency_code='UAH',effective_from=START,effective_to=END,
            scheduled_minutes=minutes,worked_minutes=minutes))
        inputs.append(source)
    await db.flush()
    period.status='finalized';period.finalized_by=case.creator.id;period.finalized_at=datetime.now(UTC)
    await db.flush();case.calculations=[]
    for source in inputs:
        case.calculations.append(await calculate_payroll_input(db,company_id=case.company.id,payroll_input_id=source.id,
            calculated_by=case.creator.id,minimum_wage_context={'full_time_norm_minutes':10560,
            'norm_reference':'SYNTHETIC confirmed full-time September calendar'}))
    for component,rate in [(Component.PERSONAL_INCOME_TAX,'.18'),(Component.MILITARY_LEVY,'.05'),(Component.UNIFIED_SOCIAL_CONTRIBUTION,'.22')]:
        await create_statutory_rate(db,company_id=case.company.id,component=component,rate=D(rate),
            effective_from=date(2026,1,1),effective_to=None,actor_user_id=case.creator.id)
    if claim:
        application=await doc(db,case)
        case.claim=await register_claim(db,case,application)
        await approve(db,case,case.claim)
    await db.commit()
    return case


async def assess(db,case,calculation):
    return await calculate_payroll_statutory_result(db,company_id=case.company.id,
        payroll_calculation_id=calculation.id,actor_user_id=case.creator.id)


@pytest.mark.parametrize('reverse',[False,True])
async def test_psp_once_across_internal_contracts_and_preserves_salary(psp_engine,reverse):
    async with AsyncSession(psp_engine,expire_on_commit=False) as db:
        case=await seed_month(db,peers=True)
        before=[snapshot_row(row) for row in (await db.scalars(select(PayrollCalculationLine).where(
            PayrollCalculationLine.company_id==case.company.id).order_by(PayrollCalculationLine.id))).all()]
        results=[]
        for calc in (list(reversed(case.calculations)) if reverse else case.calculations):
            results.append(await assess(db,case,calc));await db.commit()
        decision=await db.scalar(select(Decision).where(Decision.company_id==case.company.id))
        assert decision.decision['mode']=='AUTHORITATIVE_CLAIM'
        assert D(decision.decision['entitlement']['applied'])==D('1664')
        assert D(decision.decision['entitlement']['eligible_wage'])==D('4000')
        assert decision.decision_sha256==source_hash(decision.decision)
        assert len((await db.scalars(select(Binding).where(Binding.company_id==case.company.id))).all())==2
        lines=(await db.scalars(select(TaxLine).where(TaxLine.company_id==case.company.id))).all()
        pit=[row for row in lines if row.component=='personal_income_tax']
        assert sum(row.amount for row in pit)==D('420.48')
        assert sum(row.benefit_amount_applied for row in pit)==D('1664')
        assert {row.source_psp_decision_id for row in pit}=={decision.id}
        assert all(row.benefit_amount_applied==0 and row.source_psp_decision_id is None
            for row in lines if row.component!='personal_income_tax')
        assert sum(row.employee_withholding_amount for row in results)==D('620.48')
        assert before==[snapshot_row(row) for row in (await db.scalars(select(PayrollCalculationLine).where(
            PayrollCalculationLine.company_id==case.company.id).order_by(PayrollCalculationLine.id))).all()]
        assert (await assess(db,case,case.calculations[0])).id in {row.id for row in results}


async def test_no_claim_has_proven_zero_decision_not_a_manual_benefit(psp_engine):
    async with AsyncSession(psp_engine,expire_on_commit=False) as db:
        case=await seed_month(db,claim=False);result=await assess(db,case,case.calculations[0]);await db.commit()
        decision=await db.scalar(select(Decision).where(Decision.company_id==case.company.id))
        assert decision.decision['mode']=='NO_CLAIM'
        assert decision.source_snapshot['claim']['entitlement_claim_id'] is None
        assert result.employee_withholding_amount==D('920')
        assert D(decision.decision['entitlement']['applied'])==0


async def test_pending_claim_prevents_any_financial_or_binding_write(psp_engine):
    async with AsyncSession(psp_engine,expire_on_commit=False) as db:
        case=await seed_month(db,claim=False)
        application=await doc(db,case);await register_claim(db,case,application);await db.commit()
        with pytest.raises(PayrollStatutoryValidationError,match='PENDING_PSP_FACTS'):
            await assess(db,case,case.calculations[0])
        assert await db.scalar(select(Result.id).where(Result.company_id==case.company.id)) is None
        assert await db.scalar(select(Decision.id).where(Decision.company_id==case.company.id)) is None
        assert await db.scalar(select(Binding.id).where(Binding.company_id==case.company.id)) is None


async def test_runtime_cannot_forge_cutover_witness_or_rewrite_decision(psp_engine):
    async with AsyncSession(psp_engine,expire_on_commit=False) as db:
        case=await seed_month(db);result=await assess(db,case,case.calculations[0]);await db.commit()
        decision=await db.scalar(select(Decision).where(Decision.company_id==case.company.id))
        for model,identifier,values in [(Result,result.id,{'psp_legacy_accepted':True}),
                                       (Decision,decision.id,{'decision':{'mode':'FORGED'}})]:
            with pytest.raises(DBAPIError):
                async with db.begin_nested():
                    await db.execute(update(model).where(model.company_id==case.company.id,model.id==identifier).values(**values))
        await db.rollback()
