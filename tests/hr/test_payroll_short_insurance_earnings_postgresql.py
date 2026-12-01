"""Synthetic actual-earnings documents on real PostgreSQL; no fabricated live evidence."""
import os
from datetime import date,timedelta,datetime,UTC
from decimal import Decimal as D
import pytest
from sqlalchemy import select,func,text
from sqlalchemy.ext.asyncio import AsyncSession
from test_employee_foundation import employee_engine
from test_payroll_sick_first_day import setup_first_day
from test_payroll_sick_child_care import care_payload
from test_payroll_external_insurance import external_payload
from app.models.employee import Employee
from app.models.leave_request import LeaveRequest
from app.models.payroll_short_insurance_earnings import PayrollShortInsuranceEarnings
from app.schemas.payroll_insurance_evidence import InsuranceEvidenceCreate
from app.services.payroll_insurance_evidence_service import create_insurance_evidence,review_insurance_evidence,PayrollInsuranceEvidenceError
from app.services.payroll_sick_history_service import calculate_sick_from_history
pytestmark=[pytest.mark.asyncio,pytest.mark.skipif(os.getenv('RUN_POSTGRES_E2E')!='1',reason='Isolated PostgreSQL required')]


def document(issued):
    return dict(reference='SYNTHETIC actual earnings register',sha256='c'*64,
        issuer='SYNTHETIC employer',issued_on=issued.isoformat())


async def short_setup(db,*,external=False,child=False,cross_month=False,exclude=False,start_override=None,case_override=None,unit_earnings=100):
    start=date(2026,8,20) if cross_month else date(2026,9,10)
    case=date(2026,9,10) if cross_month else date(2026,9,28)
    start=start_override or start;case=case_override or case
    company,user,contract,rate,leave,old=await setup_first_day(db,hire=start)
    leave.start_date=case;leave.end_date=case+timedelta(days=6)
    if external:
        contract.employment_kind='external_secondary'
        employee=await db.get(Employee,contract.employee_id);employee.tax_number='1234567890'
    await db.flush()
    periods=[];cursor=start
    while cursor<case:
        month_end=(cursor.replace(day=28)+timedelta(days=4)).replace(day=1)-timedelta(days=1)
        end=min(month_end,case-timedelta(days=1))
        periods.append(dict(start=cursor.isoformat(),end=end.isoformat(),
            contribution_bearing_earnings=str(((end-cursor).days+1)*unit_earnings),document=document(case)))
        cursor=end+timedelta(days=1)
    packet=dict(employment_contract_id=contract.id,periods=periods,exclusions=[])
    if exclude:
        packet['exclusions']=[dict(start='2026-09-15',end='2026-09-16',reason='unpaid_leave',document=document(case))]
        periods[0]['contribution_bearing_earnings']='1600'
        db.add(LeaveRequest(company_id=company.id,employment_contract_id=contract.id,leave_type='unpaid',
            start_date=date(2026,9,15),end_date=date(2026,9,16),status='approved',requested_by=user.id,
            approved_by=user.id,approved_at=datetime.now(UTC)));await db.flush()
    values={name:getattr(old,name) for name in InsuranceEvidenceCreate.model_fields}
    values.update(case_start=case,issued_on=case,short_earnings=packet,request_key='actual-short-earnings')
    if child:
        care=care_payload();care.update(care_start=case.isoformat(),care_end=leave.end_date.isoformat())
        values['child_care']=care
    if external:
        ext=external_payload(contract.id);ext['case_start']=case.isoformat()
        ext['medical_certificate']=document(case);ext['employer_roster_document']=document(case)
        cert=ext['certificates'][0];cert['document']=document(case)
        cert['months']=[dict(month=date.fromisoformat(p['start']).replace(day=1).isoformat(),
                            covered_through=p['end'],contribution_bearing_earnings='30000') for p in periods]
        values['external_employment']=ext
    evidence=await create_insurance_evidence(db,company_id=company.id,data=InsuranceEvidenceCreate(**values),created_by=user.id)
    return company,user,contract,leave,old.reviewed_by,values,evidence


@pytest.mark.parametrize('external,child,cross_month,exclude',[
    (False,False,False,False),(True,False,False,False),(True,True,False,False),
    (False,False,True,False),(True,False,True,False),(False,False,False,True)])
async def test_actual_short_period_calculation(employee_engine,external,child,cross_month,exclude):
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        company,user,contract,leave,reviewer,values,evidence=await short_setup(db,external=external,child=child,cross_month=cross_month,exclude=exclude)
        await review_insurance_evidence(db,company_id=company.id,evidence_id=evidence.id,reviewed_by=reviewer,approved=True)
        args=dict(company_id=company.id,leave_request_id=leave.id,insurance_evidence_id=evidence.id,calculated_by=user.id)
        row=await calculate_sick_from_history(db,**args)
        assert row.eligible_days==(21 if cross_month else 16 if exclude else 18)
        assert row.daily_benefit_amount==100 and row.sick_pay_amount==700
        assert row.employer_amount==(0 if child else 500)
        assert row.insurer_amount==(700 if child else 200)
        sources=list((await db.scalars(select(PayrollShortInsuranceEarnings).where(PayrollShortInsuranceEarnings.insurance_evidence_id==evidence.id))).all())
        assert len(sources)==(2 if cross_month else 1)
        assert (await calculate_sick_from_history(db,**args)).id==row.id
        assert row.insurance_assessment['short_earnings']==evidence.short_earnings


@pytest.mark.parametrize('problem',['missing_exclusion','wrong_contract','incomplete_period','changed_source'])
async def test_short_period_rejects_incomplete_or_changed_evidence(employee_engine,problem):
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        company,user,contract,leave,reviewer,values,evidence=await short_setup(db,exclude=problem=='missing_exclusion')
        if problem=='changed_source':
            source=await db.scalar(select(PayrollShortInsuranceEarnings).where(PayrollShortInsuranceEarnings.insurance_evidence_id==evidence.id))
            source.earnings+=1;await db.flush()
            with pytest.raises(PayrollInsuranceEvidenceError,match='differ'):
                await review_insurance_evidence(db,company_id=company.id,evidence_id=evidence.id,reviewed_by=reviewer,approved=True)
            return
        values['request_key']='invalid-short-packet'
        if problem=='missing_exclusion':values['short_earnings']['exclusions']=[]
        if problem=='wrong_contract':values['short_earnings']['employment_contract_id']+=100000
        if problem=='incomplete_period':values['short_earnings']['periods'][0]['start']='2026-09-11'
        with pytest.raises(PayrollInsuranceEvidenceError):
            await create_insurance_evidence(db,company_id=company.id,data=InsuranceEvidenceCreate(**values),created_by=user.id)


async def test_corrected_actual_earnings_preserve_original_calculation(employee_engine):
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        company,user,contract,leave,reviewer,values,evidence=await short_setup(db)
        await review_insurance_evidence(db,company_id=company.id,evidence_id=evidence.id,reviewed_by=reviewer,approved=True)
        args=dict(company_id=company.id,leave_request_id=leave.id,insurance_evidence_id=evidence.id,calculated_by=user.id)
        original=await calculate_sick_from_history(db,**args)
        values['request_key']='corrected-short-earnings';values['short_earnings']['periods'][0]['contribution_bearing_earnings']='3600'
        corrected=await create_insurance_evidence(db,company_id=company.id,data=InsuranceEvidenceCreate(**values),created_by=user.id)
        await review_insurance_evidence(db,company_id=company.id,evidence_id=corrected.id,reviewed_by=reviewer,approved=True)
        replacement,sources=await calculate_sick_from_history(db,**dict(args,insurance_evidence_id=corrected.id),_preview_replacement_of=original.id)
        assert replacement.sick_pay_amount==1400 and original.sick_pay_amount==700
        assert any(source.source_type=='short_insurance_earnings' for source in sources)


from payroll_migrated_evidence_fixtures import migrated_evidence_engine

@pytest.mark.parametrize('migrated_evidence_engine',['short_insurance'],indirect=True)
async def test_short_actual_earnings_runtime_schema_guards_and_rollback(migrated_evidence_engine):
    from sqlalchemy.exc import DBAPIError
    async with AsyncSession(migrated_evidence_engine,expire_on_commit=False) as db:
        async with db.begin():
            company,user,contract,leave,reviewer,_,evidence=await short_setup(db,external=True)
            company_id=company.id
            assert await db.scalar(text('SELECT current_user'))=='erp_user'
            await review_insurance_evidence(db,company_id=company.id,evidence_id=evidence.id,reviewed_by=reviewer,approved=True)
            row=await calculate_sick_from_history(db,company_id=company.id,leave_request_id=leave.id,insurance_evidence_id=evidence.id,calculated_by=user.id)
            assert row.sick_pay_amount==700
            with pytest.raises(DBAPIError,match='Actual short insurance earnings are immutable'):
                async with db.begin_nested():
                    await db.execute(text('UPDATE payroll_short_insurance_earnings SET earnings=earnings+1 WHERE insurance_evidence_id=:id'),{'id':evidence.id})
            with pytest.raises(DBAPIError,match='pending evidence packet'):
                async with db.begin_nested():
                    await db.execute(text("INSERT INTO payroll_short_insurance_earnings(company_id,insurance_evidence_id,period_start,period_end,earnings,eligible_days,document) SELECT company_id,insurance_evidence_id,period_start,period_end,earnings,eligible_days,document FROM payroll_short_insurance_earnings WHERE insurance_evidence_id=:id"),{'id':evidence.id})
            await db.rollback()
        assert await db.scalar(text('SELECT count(*) FROM companies WHERE id=:id'),{'id':company_id})==0


@pytest.mark.parametrize('external',[False,True])
async def test_all_documented_excluded_days_use_actual_contractual_salary(employee_engine,external):
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        company,user,contract,leave,reviewer,values,_=await short_setup(db,external=external)
        values['request_key']='all-days-excluded'
        period=values['short_earnings']['periods'][0]
        period['contribution_bearing_earnings']='0'
        values['short_earnings']['exclusions']=[dict(start=period['start'],end=period['end'],reason='unpaid_leave',document=period['document'])]
        if external:
            values['external_employment']['certificates'][0].update(case_average_daily='1000',case_average_document=document(leave.start_date))
        evidence=await create_insurance_evidence(db,company_id=company.id,data=InsuranceEvidenceCreate(**values),created_by=user.id)
        await review_insurance_evidence(db,company_id=company.id,evidence_id=evidence.id,reviewed_by=reviewer,approved=True)
        row=await calculate_sick_from_history(db,company_id=company.id,leave_request_id=leave.id,insurance_evidence_id=evidence.id,calculated_by=user.id)
        assert row.daily_benefit_amount==1000 and row.sick_pay_amount==7000
        assert row.insurance_assessment['basis_method']=='documented_no_earnings_monthly_salary'
        assert row.reference_period_start==date(2026,9,10) and row.reference_period_end==date(2026,9,27)


async def test_zero_earnings_without_documented_excused_absence_cannot_invent_salary(employee_engine):
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        company,user,contract,leave,reviewer,values,_=await short_setup(db)
        values['request_key']='unexplained-zero-earnings';values['short_earnings']['periods'][0]['contribution_bearing_earnings']='0'
        evidence=await create_insurance_evidence(db,company_id=company.id,data=InsuranceEvidenceCreate(**values),created_by=user.id)
        await review_insurance_evidence(db,company_id=company.id,evidence_id=evidence.id,reviewed_by=reviewer,approved=True)
        with pytest.raises(PayrollInsuranceEvidenceError,match='Zero earnings without'):
            await calculate_sick_from_history(db,company_id=company.id,leave_request_id=leave.id,insurance_evidence_id=evidence.id,calculated_by=user.id)


async def test_short_internal_secondary_uses_documented_primary_month(employee_engine):
    from app.models.employment_contract import EmploymentContract
    from app.schemas.payroll_opening import PayrollEarningsHistoryInput
    from app.services.payroll_opening_service import import_earnings_history
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        company,user,contract,leave,reviewer,_,evidence=await short_setup(db)
        contract.employment_kind='internal_secondary'
        primary=EmploymentContract(company_id=company.id,employee_id=contract.employee_id,
            contract_number='SYNTHETIC primary',contract_type='standard',work_arrangement='full_time',
            employment_kind='primary',start_date=date(2026,1,1),status='active',created_by=user.id)
        db.add(primary);await db.flush()
        await import_earnings_history(db,company_id=company.id,contract_id=primary.id,
            data=PayrollEarningsHistoryInput(month=date(2026,9,1),cutover_date=date(2026,10,1),
                gross_amount=30000,vacation_earnings=30000,sick_earnings=30000,vacation_days=30,sick_days=27,
                source_reference='SYNTHETIC documented primary payroll'),created_by=user.id)
        await review_insurance_evidence(db,company_id=company.id,evidence_id=evidence.id,reviewed_by=reviewer,approved=True)
        row=await calculate_sick_from_history(db,company_id=company.id,leave_request_id=leave.id,insurance_evidence_id=evidence.id,calculated_by=user.id)
        assert row.daily_benefit_amount==100 and row.sick_pay_amount==700
        assert row.insurance_assessment['combined_insurance_months'][0]['combined_earnings']=='31800.00'
