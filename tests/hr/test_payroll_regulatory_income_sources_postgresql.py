"""SYNTHETIC retained wages/absence -> actual native tax -> internal 4DF.

No financial mocks, approval-registry changes, or claimed official filing.
Vacation tests explicitly prove source binding, not period finalization.
"""
import json
import os
from copy import deepcopy
from datetime import date
from decimal import Decimal as D
from types import SimpleNamespace as Row
from uuid import uuid4
import xml.etree.ElementTree as ET
import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from test_employee_foundation import employee_engine
from test_payroll_tax_policy_corrections_postgresql import tax_engine, _install_guard_migration
from test_payroll_psp_claims_postgresql import psp_engine
from test_payroll_minimum_wage_month_corrections_postgresql import minimum_month_engine
from test_payroll_income_classification_postgresql import classification_engine, seed, classify
from test_payroll_psp_tax_corrections_postgresql import financial_setup
from test_payroll_leave_correction_financial_postgresql import setup as vacation_setup
from test_payroll_sick_accounting import sick_accounting_setup
from test_payroll_regulatory_artifact_postgresql import report, request, persist
from app.models.employee import Employee
from app.models.company import Company
from app.models.employment_contract import EmploymentContract
from app.models.payroll import PayrollPeriod, PayrollCalculation
from app.models.payroll_psp import PayrollPSPMonthlyDecision as Decision, PayrollCalculationPSPBinding as Binding
from app.models.payroll_regulatory_artifact import PayrollRegulatoryArtifact as Artifact
from app.models.user import User
from app.services.payroll_statutory_service import calculate_payroll_statutory_result
from app.services.payroll_taxpayer_identity_review_service import create_identity_review, decide_identity_review
from app.services.payroll_regulatory_artifact_service import read_regulatory_artifact
from app.services.payroll_regulatory_artifact_source import RegulatoryArtifactError
from app.services.payroll_regulatory_income_source_binding import verify_native_4df_income_bindings, RegulatoryIncomeSourceError
from app.services.payroll_tax_policy_correction_source import canonical, snapshot_row

pytestmark=[pytest.mark.asyncio,pytest.mark.skipif(os.getenv('RUN_POSTGRES_E2E')!='1',reason='Disposable PostgreSQL required')]


@pytest_asyncio.fixture
async def income_binding_engine(classification_engine):
    await _install_guard_migration(classification_engine,'p13regxml261208_internal_xml_artifacts.py')
    await _install_guard_migration(classification_engine,'p13reginc261208_internal_report_income_sources.py')
    yield classification_engine


async def prepare_report(db, case):
    case.period=await db.get(PayrollPeriod,case.calculations[0].payroll_period_id)
    case.company.edrpou='98765432';case.company.name='SYNTHETIC native income sources'
    case.employee.tax_number='0012345678';await db.flush()
    case.identity=await create_identity_review(db,company_id=case.company.id,employee_id=case.employee.id,
        tax_number=case.employee.tax_number,evidence_reference='SYNTHETIC independently checked taxpayer identity',
        valid_from=date(2026,1,1),valid_to=None,created_by=case.creator.id)
    await decide_identity_review(db,company_id=case.company.id,review_id=case.identity.id,
        reviewed_by=case.reviewer.id,approved=True)
    case.report=await report(db,case);case.data=request(case)


async def decision_for(db,case):
    binding=await db.scalar(select(Binding).where(Binding.company_id==case.company.id,
        Binding.calculation_id==case.calculations[0].id))
    return await db.get(Decision,binding.decision_id)


@pytest.mark.parametrize('amount,paid',[(1000,False),(-1000,False),(1000,True)])
async def test_reviewed_signed_salary_retains_native_dates_and_full_internal_xml(income_binding_engine,amount,paid):
    async with AsyncSession(income_binding_engine,expire_on_commit=False) as db:
        case=await seed(db,amount=amount,dated=False,claim=True)
        _,review=await classify(db,case,dated=False)
        if paid:await financial_setup(db,case,paid=True)
        else:await calculate_payroll_statutory_result(db,company_id=case.company.id,
            payroll_calculation_id=case.calculations[0].id,actor_user_id=case.creator.id)
        before=deepcopy((await decision_for(db,case)).source_snapshot)
        await prepare_report(db,case)
        out=await persist(db,case);await db.commit()
        retained=await read_regulatory_artifact(db,company_id=case.company.id,artifact_id=out['id'])
        lines=retained.source_snapshot['income_classification_bindings']
        manual=next(row for row in lines if row['line_type']=='manual_adjustment')
        assert manual['native_source']['classification_review_id']==review.id
        assert [row['earned_on'] for row in manual['earned_days']]==['2026-09-10','2026-09-20']
        assert sum(D(row['amount']) for row in manual['earned_days'])==amount
        xml=ET.fromstring(bytes(retained.xml_bytes))
        assert D(xml.findtext('DECLARBODY/R01G03A'))==D(22000)+amount
        assert D(xml.findtext('DECLARBODY/R01G03'))==(D(22000)+amount if paid else 0)
        assert all(row['candidate_income_code']=='101' and not row['statutory_mapping_approved'] for row in lines)
        assert retained.source_snapshot['official_generation']=='BLOCKED'
        assert (await persist(db,case))['id']==out['id']
        assert (await decision_for(db,case)).source_snapshot==before
        # Verify the real deployed SQL directly: changed dates with identical
        # gross totals and retained source IDs must still be rejected.
        forged=dict(company_id=case.company.id,payroll_period_id=case.period.id,
            source_snapshot=deepcopy(retained.source_snapshot))
        bad=next(row for row in forged['source_snapshot']['income_classification_bindings'] if row['line_type']=='manual_adjustment')
        bad['earned_days'][0]['earned_on']='2026-09-11'
        with pytest.raises(DBAPIError,match='earned dates'):
            async with db.begin_nested():
                await db.execute(text('SELECT erp_reginc_check(jsonb_populate_record(NULL::payroll_regulatory_artifacts,CAST(:body AS jsonb)))'),
                    {'body':json.dumps(forged)})
        assert bytes((await read_regulatory_artifact(db,company_id=case.company.id,artifact_id=out['id'])).xml_bytes)==bytes(retained.xml_bytes)


@pytest.mark.parametrize('child_care,external',[(False,False),(True,False),(True,True)])
async def test_actual_sickness_and_child_care_sources_enter_complete_internal_artifact(income_binding_engine,child_care,external):
    async with AsyncSession(income_binding_engine,expire_on_commit=False) as db:
        company,creator,contract,calc,_,_,_=await sick_accounting_setup(db,child_care=child_care,external=external)
        employee=await db.get(Employee,contract.employee_id)
        reviewer=User(email=uuid4().hex+'@example.invalid',password_hash='SYNTHETIC',first_name='Independent',last_name='Reviewer',is_active=True)
        db.add(reviewer);await db.flush()
        case=Row(company=company,creator=creator,employee=employee,reviewer=reviewer,calculations=[calc])
        await prepare_report(db,case)
        out=await persist(db,case);await db.commit()
        retained=await read_regulatory_artifact(db,company_id=company.id,artifact_id=out['id'])
        sick=next(row for row in retained.source_snapshot['income_classification_bindings'] if row['line_type']=='sick_pay')
        assert sick['native_psp_classification']=='sick' and sick['candidate_income_code']=='101'
        assert sum(D(row['amount']) for row in sick['earned_days'])==800
        assert len(sick['earned_days'])==10
        assert 'insurance_assessment' not in sick['native_source']
        assert D(ET.fromstring(bytes(retained.xml_bytes)).findtext('DECLARBODY/R01G03A'))==3900
        assert (await persist(db,case))['id']==out['id']


async def test_native_vacation_uses_exact_existing_dated_source_and_sql_refuses_relabel(income_binding_engine):
    async with AsyncSession(income_binding_engine,expire_on_commit=False) as db:
        company,creator,reviewer,source,calc,_,_=await vacation_setup(db,post=False)
        case=Row(company=company,calculations=[calc])
        period=await db.get(PayrollPeriod,calc.payroll_period_id)
        decision=await decision_for(db,case)
        bindings=await verify_native_4df_income_bindings(db,company_id=company.id,
            period=period,calculations=[calc],decision=decision)
        assert len(bindings)==1 and bindings[0]['native_psp_classification']=='leave'
        assert sum(D(row['amount']) for row in bindings[0]['earned_days'])==1000
        assert bindings[0]['native_source']['native_source_id']==source.id
        assert bindings[0]['native_source']['applicable_leave_snapshot']['used_dates']==[
            date(2026,9,day).isoformat() for day in range(1,11)]
        witness=dict(company_id=company.id,payroll_period_id=period.id,source_snapshot=dict(
            calculation_ids=[calc.id],income_binding_contract='payroll-regulatory-income-binding-v1',
            income_classification_bindings=bindings))
        await db.execute(text('SELECT erp_reginc_check(jsonb_populate_record(NULL::payroll_regulatory_artifacts,CAST(:body AS jsonb)))'),
            {'body':json.dumps(canonical(witness))})
        forged=deepcopy(witness);forged['source_snapshot']['income_classification_bindings'][0]['native_psp_classification']='salary'
        with pytest.raises(DBAPIError,match='native regulatory income'):
            async with db.begin_nested():
                await db.execute(text('SELECT erp_reginc_check(jsonb_populate_record(NULL::payroll_regulatory_artifacts,CAST(:body AS jsonb)))'),
                    {'body':json.dumps(canonical(forged))})
        # Does not claim this legacy test fixture satisfies period finalization.
        assert period.status=='draft'


async def test_cross_company_and_missing_peer_sources_never_produce_a_binding(income_binding_engine):
    from test_payroll_psp_monthly_postgresql import seed_month, assess
    async with AsyncSession(income_binding_engine,expire_on_commit=False) as db:
        case=await seed_month(db,peers=True)
        for calc in case.calculations:await assess(db,case,calc)
        decision=await decision_for(db,case)
        before=deepcopy(decision.source_snapshot)
        for company_id,calculations in [(case.company.id+999999,case.calculations),(case.company.id,case.calculations[:1])]:
            with pytest.raises(RegulatoryIncomeSourceError,match='Complete native'):
                await verify_native_4df_income_bindings(db,company_id=company_id,period=case.period,
                    calculations=calculations,decision=decision)
        assert decision.source_snapshot==before
        assert await db.scalar(select(Artifact.id).where(Artifact.company_id==case.company.id)) is None


@pytest.mark.parametrize('with_severance',[False,True])
async def test_real_paid_termination_compensation_and_separate_severance_boundary(income_binding_engine,with_severance):
    from test_payroll_leave_final_settlement_postgresql import test_termination_compensation_flows_once_through_payroll_and_payment as termination_flow
    await termination_flow(income_binding_engine,with_severance)
    async with AsyncSession(income_binding_engine,expire_on_commit=False) as db:
        calc=(await db.scalars(select(PayrollCalculation))).one()
        company=await db.get(Company,calc.company_id)
        contract=await db.get(EmploymentContract,calc.employment_contract_id)
        employee=await db.get(Employee,contract.employee_id)
        creator=await db.get(User,calc.calculated_by)
        reviewer=User(email=uuid4().hex+'@example.invalid',password_hash='SYNTHETIC',first_name='Independent',last_name='Reviewer',is_active=True)
        db.add(reviewer);await db.flush()
        case=Row(company=company,creator=creator,employee=employee,reviewer=reviewer,calculations=[calc])
        before=deepcopy((await decision_for(db,case)).source_snapshot)
        await prepare_report(db,case)
        if with_severance:
            with pytest.raises(RegulatoryArtifactError,match='classification'):
                await persist(db,case)
            assert await db.scalar(select(Artifact.id).where(Artifact.company_id==company.id)) is None
        else:
            out=await persist(db,case);await db.commit()
            saved=await read_regulatory_artifact(db,company_id=company.id,artifact_id=out['id'])
            component=next(row for row in saved.source_snapshot['income_classification_bindings'] if row['line_type']=='leave_compensation')
            assert component['earned_days']==[{'earned_on':'2026-09-30','amount':'1700'}]
            assert component['native_source']['termination_event_id']
            assert component['native_source']['compensation_date']=='2026-09-30'
            xml=ET.fromstring(bytes(saved.xml_bytes))
            assert D(xml.findtext('DECLARBODY/R01G03A'))==D(xml.findtext('DECLARBODY/R01G03'))==23700
        assert (await decision_for(db,case)).source_snapshot==before


async def test_unknown_contract_type_remains_blocked_before_internal_generation(income_binding_engine):
    async with AsyncSession(income_binding_engine,expire_on_commit=False) as db:
        case=await seed(db,amount=1000,dated=False,claim=False)
        case.contract.contract_type='unclassified-private-contract'
        await db.flush()
        await classify(db,case,dated=False)
        await calculate_payroll_statutory_result(db,company_id=case.company.id,
            payroll_calculation_id=case.calculations[0].id,actor_user_id=case.creator.id)
        await prepare_report(db,case)
        with pytest.raises(RegulatoryArtifactError,match='classified company contract'):
            await persist(db,case)
        assert await db.scalar(select(Artifact.id).where(Artifact.company_id==case.company.id)) is None
