import os
from calendar import monthrange
from datetime import date, datetime, UTC
from decimal import Decimal as D
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from test_employee_foundation import employee_engine
from test_payroll_vacation_postgresql import _seed_identity
from payroll_verified_evidence_helper import verified_evidence
from app.models.employment_contract import EmploymentContract
from app.models.employee_salary_rate import EmployeeSalaryRate
from app.models.payroll import (PayrollPeriod, PayrollInput, PayrollCalculation,
    PayrollInputSalarySlice, PayrollCalculationLine)
from app.models.payroll_psp import PayrollPSPMonthlyDecision as Decision, PayrollCalculationPSPBinding as Binding
from app.models.payroll_statutory import PayrollStatutoryResult as Result
from app.services.payroll_calculation_service import derive_gross_calculation
from app.models.payroll_statutory import PayrollStatutoryComponent as Component, PayrollStatutoryResultLine as Line
from app.models.payroll_tax import PayrollStatutoryBaseRule
from app.services.payroll_statutory_service import create_statutory_rate, calculate_payroll_statutory_result, PayrollStatutoryValidationError

pytestmark=[pytest.mark.asyncio,pytest.mark.skipif(os.getenv('RUN_POSTGRES_E2E')!='1',reason='PostgreSQL required')]


async def setup_month(db, amounts, floor, ceiling, rate=D('.22'), *, case=None,
                      month=9, primary_start=None, primary_end=None, primary_minutes=960,
                      primary_scheduled=None):
    """Synthetic employee-month. Derive each earning from its dated rate and frozen minutes."""
    if case is None:
        company,user,employee,primary=await _seed_identity(db)
    else:
        company,user,employee,primary=case.company,case.creator,case.employee,case.contract
    primary.employment_kind='primary'
    if primary_start:
        primary.start_date=primary_start
    if primary_end:
        primary.end_date=primary_end
        primary.status='ended'
    contracts=[primary]
    if len(amounts)==2:
        secondary=EmploymentContract(company_id=company.id,employee_id=employee.id,contract_number='SECOND',
            contract_type='standard',work_arrangement='part_time',employment_kind='internal_secondary',
            start_date=date(2026,1,1),status='active',created_by=user.id)
        db.add(secondary)
        contracts.append(secondary)
    assert len(contracts)==len(amounts)
    period=PayrollPeriod(company_id=company.id,year=2026,month=month,start_date=date(2026,month,1),
        end_date=date(2026,month,monthrange(2026,month)[1]),status='finalized',
        created_by=user.id,finalized_by=user.id,finalized_at=datetime.now(UTC))
    db.add(period);await db.flush()
    calcs=[]
    norm={8:10080,9:10560}[month]
    for contract,amount in zip(contracts,amounts,strict=True):
        start=max(period.start_date,contract.start_date)
        end=min(period.end_date,contract.end_date or period.end_date)
        minutes=(primary_minutes if contract is primary else 480) if D(amount) else 0
        scheduled=primary_scheduled if contract is primary and primary_scheduled is not None else minutes
        # A zero month has a real rate and zero worked minutes. Tax is never
        # derived from an unsubstantiated header or a synthetic positive wage.
        monthly=(D(amount)*norm/minutes).quantize(D('.01')) if minutes else D('22000')
        salary=EmployeeSalaryRate(company_id=company.id,employment_contract_id=contract.id,
            rate_type='monthly',amount=monthly,currency_code='UAH',effective_from=start,created_by=user.id)
        source=PayrollInput(company_id=company.id,payroll_period_id=period.id,employment_contract_id=contract.id,
            monthly_norm_minutes=norm,scheduled_minutes=scheduled,worked_minutes=minutes,created_by=user.id)
        db.add_all([salary,source]);await db.flush()
        part=PayrollInputSalarySlice(company_id=company.id,payroll_input_id=source.id,salary_rate_id=salary.id,
            salary_rate_type=salary.rate_type,salary_rate_amount=salary.amount,currency_code=salary.currency_code,
            effective_from=start,effective_to=end,scheduled_minutes=scheduled,worked_minutes=minutes)
        db.add(part);await db.flush()
        currency,gross,lines=derive_gross_calculation(period=period,payroll_input=source,salary_slices=[part])
        assert gross==D(amount) and len(lines)==1
        calc=PayrollCalculation(company_id=company.id,payroll_period_id=period.id,payroll_input_id=source.id,
            employment_contract_id=contract.id,gross_amount=gross,currency_code=currency,calculated_by=user.id)
        db.add(calc);await db.flush();calcs.append(calc)
        db.add(PayrollCalculationLine(company_id=company.id,payroll_calculation_id=calc.id,**lines[0]))
    await db.flush()
    for component,value in [(Component.PERSONAL_INCOME_TAX,D('.18')),(Component.MILITARY_LEVY,D('.05')),
                            (Component.UNIFIED_SOCIAL_CONTRIBUTION,rate)]:
        await create_statutory_rate(db,company_id=company.id,component=component,rate=value,
            effective_from=date(2026,1,1),effective_to=None,actor_user_id=user.id)
    for kind in ('primary','internal_secondary'):
        db.add(PayrollStatutoryBaseRule(company_id=company.id,component=Component.UNIFIED_SOCIAL_CONTRIBUTION.value,
            employment_kind=kind,base_mode='gross',benefit_amount=0,
            minimum_base_amount=D(floor) if floor and kind=='primary' else None,
            maximum_base_amount=D(ceiling) if ceiling else None,exemption_applies=False,
            rule_code='AGGREGATE_TEST',rule_version='1',effective_from=date(2026,1,1),created_by=user.id))
    await db.flush()
    return company,user,calcs


@pytest.mark.parametrize('amounts,floor,ceiling,expected_bases,expected_total',[
    (('1000','500'),'8000','10000',('7500','500'),'1760'),
    (('8000','7000'),None,'10000',('8000','2000'),'2200'),
    (('2.30','7.71'),None,None,('2.30','7.71'),'2.20'),
])
async def test_employee_usc_limits_and_rounding_independent_of_call_order(employee_engine,amounts,floor,ceiling,expected_bases,expected_total):
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        company,user,calcs=await setup_month(db,amounts,floor,ceiling)
        results={}
        for index in (1,0):
            results[index]=await calculate_payroll_statutory_result(db,company_id=company.id,
                payroll_calculation_id=calcs[index].id,actor_user_id=user.id)
        total=D(0)
        for index in (0,1):
            line=await db.scalar(select(Line).where(Line.payroll_statutory_result_id==results[index].id,
                Line.component==Component.UNIFIED_SOCIAL_CONTRIBUTION.value))
            assert line.base_amount==D(expected_bases[index])
            total+=line.amount
        assert total==D(expected_total)
        assert (await calculate_payroll_statutory_result(db,company_id=company.id,
            payroll_calculation_id=calcs[0].id,actor_user_id=user.id)).id==results[0].id


async def test_missing_employee_contract_calculation_blocks_tax(employee_engine):
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        company,user,calcs=await setup_month(db,('1000','500'),'8000','10000')
        calcs[1].revision=2;await db.flush()
        with pytest.raises(PayrollStatutoryValidationError,match='COMPLETE_EMPLOYEE_MONTH_REQUIRED'):
            await calculate_payroll_statutory_result(db,company_id=company.id,payroll_calculation_id=calcs[0].id,actor_user_id=user.id)

        for model in (Result,Decision,Binding):
            assert await db.scalar(select(model).where(model.company_id==company.id)) is None


async def test_changed_peer_is_not_combined_with_saved_usc(employee_engine):
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        company,user,calcs=await setup_month(db,('8000','7000'),None,'10000')
        await calculate_payroll_statutory_result(db,company_id=company.id,payroll_calculation_id=calcs[1].id,actor_user_id=user.id)
        decision=await db.scalar(select(Decision).where(Decision.company_id==company.id))
        frozen=decision.source_scope_sha256
        calcs[0].gross_amount=D('9000');await db.flush()
        with pytest.raises(PayrollStatutoryValidationError,match='EARNING_SOURCES_DO_NOT_RECONCILE'):
            await calculate_payroll_statutory_result(db,company_id=company.id,payroll_calculation_id=calcs[0].id,actor_user_id=user.id)
        earning=await db.scalar(select(PayrollCalculationLine).where(
            PayrollCalculationLine.payroll_calculation_id==calcs[0].id))
        earning.amount=calcs[0].gross_amount
        await db.flush()
        with pytest.raises(PayrollStatutoryValidationError,match='MONTH_SOURCE_CHANGED_REQUIRES_NEW_REVISION'):
            await calculate_payroll_statutory_result(db,company_id=company.id,payroll_calculation_id=calcs[0].id,actor_user_id=user.id)

        await db.refresh(decision)
        assert decision.source_scope_sha256==frozen
        results=list((await db.scalars(select(Result).where(Result.company_id==company.id))).all())
        assert len(results)==1 and results[0].payroll_calculation_id==calcs[1].id
        assert results[0].employer_contribution_amount==D('440')


@pytest.mark.parametrize('amounts,limit,benefit,expected_benefit,expected_pit',[
    (('1000','1500'),'3000','1600','1600','162'),
    (('2000','1500'),'3000','1600','0','630'),
])
async def test_employee_benefit_is_once_and_subject_to_aggregate_income(employee_engine,amounts,limit,benefit,expected_benefit,expected_pit):
    from app.models.payroll_tax import PayrollEmployeeTaxProfile
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        company,user,calcs=await setup_month(db,amounts,None,None)
        employment=await db.get(EmploymentContract,calcs[0].employment_contract_id)
        evidence = await verified_evidence(
            db,
            company_id=company.id,
            employee_id=employment.employee_id,
            created_by=user.id,
            entitlement_type='benefit',
            entitlement_code='Signed entitlement',
        )
        profile=PayrollEmployeeTaxProfile(company_id=company.id,employee_id=employment.employee_id,
            employment_contract_id=employment.id,category='benefit_eligible',benefit_code='Signed entitlement',tax_evidence_id=evidence.id,
            effective_from=date(2026,1,1),created_by=user.id)
        db.add(profile)
        db.add(PayrollStatutoryBaseRule(company_id=company.id,component=Component.PERSONAL_INCOME_TAX.value,
            tax_profile_category='benefit_eligible',base_mode='gross_after_benefit',benefit_amount=D(benefit),
            benefit_income_limit=D(limit),rule_code='BENEFIT_TEST',rule_version='1',effective_from=date(2026,1,1),created_by=user.id))
        await db.flush()
        # Historical rule arithmetic remains testable without granting a new
        # benefit on a generic profile. Fresh results need a native claim.
        from app.services.payroll_dated_employee_statutory import dated_employee_plan
        _,plans=await dated_employee_plan(db,company_id=company.id,calculation=calcs[0])
        pit=[g for groups in plans.values() for g in groups if g['component']==Component.PERSONAL_INCOME_TAX]
        assert len(pit)==2
        assert sum(g['benefit'] for g in pit)==D(expected_benefit)
        assert sum(g['tax'] for g in pit)==D(expected_pit)
        assert all(g['employee_gross']==sum(map(D,amounts)) for g in pit)
        assert pit[0]['profile'].id==profile.id and pit[0]['rule'].benefit_income_limit==D(limit)
        if D(expected_benefit):
            assert all(g['benefit_profile'].id==profile.id and g['benefit_limit']==D(limit) for g in pit)
            with pytest.raises(PayrollStatutoryValidationError,match='NATIVE_PSP_CLAIM_REQUIRED_FOR_NEW_ENTITLEMENT'):
                await calculate_payroll_statutory_result(db,company_id=company.id,
                    payroll_calculation_id=calcs[1].id,actor_user_id=user.id)
            for model in (Result,Decision,Binding):
                assert await db.scalar(select(model).where(model.company_id==company.id)) is None
        else:
            for source in reversed(calcs):
                await calculate_payroll_statutory_result(db,company_id=company.id,
                    payroll_calculation_id=source.id,actor_user_id=user.id)
            rows=list((await db.scalars(select(Line).where(Line.company_id==company.id,
                Line.component==Component.PERSONAL_INCOME_TAX.value))).all())
            assert len(rows)==2 and sum(r.amount for r in rows)==D(expected_pit)
            assert all(r.benefit_amount_applied==0 for r in rows)
            decision=await db.scalar(select(Decision).where(Decision.company_id==company.id))
            assert decision.decision['mode']=='NO_CLAIM'


@pytest.mark.parametrize('amounts,expected_benefit,expected_pit',[
    (('1000','1500'),'1664','150.48'),
    (('3160','1500'),'1664','539.28'),
    (('3160.01','1500'),'0','838.80'),
])
async def test_employee_native_claim_threshold(employee_engine,amounts,expected_benefit,expected_pit):
    from test_payroll_psp_claims_postgresql import setup_case, doc, register_claim, approve
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        case=await setup_case(db)
        company,user,calcs=await setup_month(db,amounts,None,None,case=case)
        application=await doc(db,case)
        claim=await register_claim(db,case,application)
        await approve(db,case,claim)
        for source in reversed(calcs):
            await calculate_payroll_statutory_result(db,company_id=company.id,
                payroll_calculation_id=source.id,actor_user_id=user.id)
        rows=list((await db.scalars(select(Line).where(Line.company_id==company.id,
            Line.component==Component.PERSONAL_INCOME_TAX.value))).all())
        assert len(rows)==2
        assert sum(r.benefit_amount_applied for r in rows)==D(expected_benefit)
        assert sum(r.amount for r in rows)==D(expected_pit)
        assert all(r.employee_gross_amount==sum(map(D,amounts)) for r in rows)
        decision=(await db.scalars(select(Decision).where(Decision.company_id==company.id))).one()
        assert {r.source_psp_decision_id for r in rows}=={decision.id}
        assert decision.source_snapshot['claim']['entitlement_claim_id']==claim.id
        entitlement=decision.decision['entitlement']
        assert D(entitlement['eligible_wage'])==sum(map(D,amounts))
        assert D(entitlement['applied'])==D(expected_benefit)
        assert {D(c['income_limit']) for c in entitlement['candidates']}=={D('4660')}
        if D(expected_benefit):
            assert decision.decision['mode']=='AUTHORITATIVE_CLAIM'
            assert all(r.benefit_income_limit_applied==D('4660') for r in rows)
        else:
            assert decision.decision['mode']=='INELIGIBLE'
            assert all(r.benefit_income_limit_applied is None for r in rows)


@pytest.mark.parametrize('rate,amounts,expected',[
    (D('.0841'),('1000','500'),'126.15'),
    (D('.22'),('0','0'),'0'),
])
async def test_employee_usc_floor_excludes_disability_and_zero_income(employee_engine,rate,amounts,expected):
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        company,user,calcs=await setup_month(db,amounts,'8000','10000',rate=rate)
        total=D(0)
        for calculation in calcs:
            result=await calculate_payroll_statutory_result(db,company_id=company.id,
                payroll_calculation_id=calculation.id,actor_user_id=user.id)
            total+=result.employer_contribution_amount
        assert total==D(expected)
        from test_payroll_settlement_migrations import assert_history_preserved
        await assert_history_preserved(db,'13d4a7b8c011_employee_tax_benefit_limits.py')


@pytest.mark.parametrize('kind,rate,amount,expected',[
    ('primary',D('.22'),'1000','1760'),
    ('primary',D('.0841'),'1000','84.10'),
    ('external_secondary',D('.22'),'1000','220'),
    ('primary',D('.22'),'0','0'),
])
async def test_single_contract_usc_floor_eligibility(employee_engine,kind,rate,amount,expected):
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        company,user,calcs=await setup_month(db,(amount,'0'),'8000','10000',rate=rate)
        secondary=await db.get(EmploymentContract,calcs[1].employment_contract_id)
        secondary.status='cancelled'
        primary=await db.get(EmploymentContract,calcs[0].employment_contract_id)
        primary.employment_kind=kind
        await db.flush()
        result=await calculate_payroll_statutory_result(db,company_id=company.id,
            payroll_calculation_id=calcs[0].id,actor_user_id=user.id)
        assert result.employer_contribution_amount==D(expected)


@pytest.mark.parametrize('source',['profile','base_rule'])
async def test_midmonth_tax_policy_is_not_applied_retroactively(employee_engine,source):
    from app.models.payroll_tax import PayrollEmployeeTaxProfile
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        company,user,calcs=await setup_month(db,('1000','500'),'8000','10000')
        contract=await db.get(EmploymentContract,calcs[0].employment_contract_id)
        if source=='profile':
            db.add(PayrollEmployeeTaxProfile(company_id=company.id,employee_id=contract.employee_id,
                employment_contract_id=contract.id,category='standard',effective_from=date(2026,9,15),created_by=user.id))
        else:
            rule=await db.scalar(select(PayrollStatutoryBaseRule).where(
                PayrollStatutoryBaseRule.company_id==company.id,PayrollStatutoryBaseRule.employment_kind=='primary'))
            rule.effective_from=date(2026,9,15)
        await db.flush()
        with pytest.raises(PayrollStatutoryValidationError,match='Dated attendance does not reconcile to frozen salary minutes'):
            await calculate_payroll_statutory_result(db,company_id=company.id,
                payroll_calculation_id=calcs[0].id,actor_user_id=user.id)


@pytest.mark.parametrize('invalid',['currency','revision'])
async def test_single_contract_requires_current_uah_earnings(employee_engine,invalid):
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        company,user,calcs=await setup_month(db,('1000','0'),None,None)
        secondary=await db.get(EmploymentContract,calcs[1].employment_contract_id)
        secondary.status='cancelled'
        if invalid=='currency':
            calcs[0].currency_code='USD'
        else:
            calcs[0].revision=2
        await db.flush()
        with pytest.raises(PayrollStatutoryValidationError,match=(
                'Dated employee taxation requires UAH' if invalid=='currency' else 'COMPLETE_EMPLOYEE_MONTH_REQUIRED')):
            await calculate_payroll_statutory_result(db,company_id=company.id,
                payroll_calculation_id=calcs[0].id,actor_user_id=user.id)


async def test_ended_contract_uses_policy_on_last_employment_day(employee_engine):
    from app.models.payroll_tax import PayrollEmployeeTaxProfile
    from app.models.payroll_statutory import PayrollStatutoryRate
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        company,user,calcs=await setup_month(db,('1000','0'),None,None,primary_end=date(2026,9,15))
        secondary=await db.get(EmploymentContract,calcs[1].employment_contract_id)
        secondary.status='cancelled'
        primary=await db.get(EmploymentContract,calcs[0].employment_contract_id)
        for rate in (await db.scalars(select(PayrollStatutoryRate).where(PayrollStatutoryRate.company_id==company.id))).all():
            rate.effective_to=primary.end_date
        db.add(PayrollEmployeeTaxProfile(company_id=company.id,employee_id=primary.employee_id,
            employment_contract_id=primary.id,category='standard',effective_from=date(2026,1,1),
            effective_to=primary.end_date,created_by=user.id))
        await db.flush()
        result=await calculate_payroll_statutory_result(db,company_id=company.id,
            payroll_calculation_id=calcs[0].id,actor_user_id=user.id)
        assert result.net_amount==D('770')
        assert result.employer_contribution_amount==D('220')


async def test_midmonth_company_rate_requires_dated_income(employee_engine):
    from app.models.payroll_statutory import PayrollStatutoryRate
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        company,user,calcs=await setup_month(db,('1000','500'),None,None)
        old=await db.scalar(select(PayrollStatutoryRate).where(
            PayrollStatutoryRate.company_id==company.id,PayrollStatutoryRate.component==Component.MILITARY_LEVY.value))
        old.effective_to=date(2026,9,14)
        await db.flush()
        await create_statutory_rate(db,company_id=company.id,component=Component.MILITARY_LEVY,
            rate=D('.06'),effective_from=date(2026,9,15),effective_to=None,actor_user_id=user.id)
        with pytest.raises(PayrollStatutoryValidationError,match='Dated attendance does not reconcile to frozen salary minutes'):
            await calculate_payroll_statutory_result(db,company_id=company.id,
                payroll_calculation_id=calcs[0].id,actor_user_id=user.id)


@pytest.mark.parametrize('invalid',['cancelled','outside_period'])
async def test_contract_must_cover_payroll_income_period(employee_engine,invalid):
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        company,user,calcs=await setup_month(db,('1000','0'),None,None)
        primary=await db.get(EmploymentContract,calcs[0].employment_contract_id)
        if invalid=='cancelled':
            primary.status='cancelled'
        else:
            primary.start_date=date(2026,10,1)
        await db.flush()
        with pytest.raises(PayrollStatutoryValidationError,match='CONTRACT_OUTSIDE_MONTH: Employment contract does not cover payroll period'):
            await calculate_payroll_statutory_result(db,company_id=company.id,
                payroll_calculation_id=calcs[0].id,actor_user_id=user.id)
        for model in (Result,Decision,Binding):
            assert await db.scalar(select(model).where(model.company_id==company.id)) is None
