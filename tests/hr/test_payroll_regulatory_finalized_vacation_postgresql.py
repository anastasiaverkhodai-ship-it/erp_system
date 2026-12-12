"""SYNTHETIC real leave/attendance/finalization/tax/payment -> retained XML.

No fabricated finalized status, financial mocks or normative approval.
"""
import os
from calendar import monthrange
from copy import deepcopy
from datetime import date, datetime
from decimal import Decimal as D
from types import SimpleNamespace as Row
from uuid import uuid4
from zoneinfo import ZoneInfo
import xml.etree.ElementTree as ET
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from test_employee_foundation import employee_engine
from test_payroll_tax_policy_corrections_postgresql import tax_engine
from test_payroll_psp_claims_postgresql import psp_engine
from test_payroll_minimum_wage_month_corrections_postgresql import minimum_month_engine
from test_payroll_income_classification_postgresql import classification_engine
from test_payroll_regulatory_income_sources_postgresql import income_binding_engine,prepare_report
from test_payroll_regulatory_artifact_postgresql import persist
from test_payroll_psp_tax_corrections_postgresql import financial_setup
from test_payroll_source_locking import sources
from app.models.company import Company
from app.models.employee import Employee
from app.models.user import User
from app.models.payroll import PayrollCalculationLine,PayrollInputSalarySlice,PayrollPeriod
from app.models.payroll_opening import PayrollEarningsHistory
from app.models.payroll_vacation import PayrollVacationCalculationSource
from app.models.payroll_psp import PayrollPSPMonthlyDecision as Decision,PayrollCalculationPSPBinding as Binding
from app.models.payroll_statutory import PayrollStatutoryComponent as Component
from app.schemas.payroll import PayrollPeriodCreate,PayrollInputCreate
from app.schemas.leave_request import LeaveRequestCreate
from app.schemas.time_attendance import AttendanceCreate
from app.schemas.payroll_leave_balance import LeaveAccountCreate,LeaveAccrualCreate
from app.services.payroll_period_service import create_payroll_period,finalize_payroll_period
from app.services.payroll_input_service import create_payroll_input
from app.services.leave_request_service import create_leave_request,approve_leave_request
from app.services.payroll_leave_balance_service import create_leave_account,accrue_leave_days,allocate_leave_days
from app.services.time_attendance_service import create_attendance
from app.services.payroll_average_history_service import calculate_vacation_from_history
from app.services.payroll_calculation_service import calculate_payroll_input
from app.services.payroll_statutory_service import create_statutory_rate
from app.services.payroll_regulatory_artifact_service import read_regulatory_artifact

pytestmark=[pytest.mark.asyncio,pytest.mark.skipif(os.getenv('RUN_POSTGRES_E2E')!='1',reason='Disposable PostgreSQL required')]


async def test_real_finalized_native_vacation_payroll_and_bank_payment_reach_internal_4df(income_binding_engine):
    async with AsyncSession(income_binding_engine,expire_on_commit=False) as db:
        foundation,contract,_=await sources(db)
        company=await db.get(Company,foundation['company'])
        creator=await db.get(User,foundation['actor'])
        employee=await db.get(Employee,contract.employee_id)
        reviewer=User(email=uuid4().hex+'@example.invalid',password_hash='SYNTHETIC',
            first_name='Independent',last_name='Reviewer',is_active=True)
        db.add(reviewer);await db.flush()
        # Actual retained opening histories, one complete eligible month each.
        # A January10 hire has February-August as the native reference window.
        histories=[]
        for month in range(2,9):
            days=monthrange(2026,month)[1]
            history=PayrollEarningsHistory(company_id=company.id,employment_contract_id=contract.id,
                month=date(2026,month,1),cutover_date=date(2026,9,1),gross_amount=D(days)*100,
                vacation_earnings=D(days)*100,sick_earnings=D(days)*100,vacation_days=days,sick_days=days,
                source_reference='SYNTHETIC verified preceding payroll and calendar '+str(month),
                request_fingerprint='SYNTHETIC-native-vacation-'+str(month),created_by=creator.id)
            db.add(history);histories.append(history)
        await db.flush()
        period=await create_payroll_period(db,company_id=company.id,created_by=creator.id,
            data=PayrollPeriodCreate(year=2026,month=9,start_date=date(2026,9,1),end_date=date(2026,9,30)))
        assert period.status=='draft' and period.finalized_at is None
        account=await create_leave_account(db,company_id=company.id,actor_id=creator.id,data=LeaveAccountCreate(
            employment_contract_id=contract.id,leave_kind='annual',entitlement_code='basic',
            period_start=contract.start_date,period_end=date(2027,1,9),
            segments=[dict(start=contract.start_date,end=date(2027,1,9),annual_days=24)],
            source_reference='SYNTHETIC actual documented working year',request_key='SYNTHETIC-leave-account'))
        await accrue_leave_days(db,company_id=company.id,account_id=account.id,actor_id=creator.id,data=LeaveAccrualCreate(
            through=date(2026,8,31),source_reference='SYNTHETIC retained employment calendar',request_key='SYNTHETIC-leave-accrual'))
        leave=await create_leave_request(db,company_id=company.id,requested_by=creator.id,data=LeaveRequestCreate(
            employment_contract_id=contract.id,leave_type='annual',start_date=date(2026,9,1),end_date=date(2026,9,10),
            reason='SYNTHETIC approved annual-leave order'))
        await allocate_leave_days(db,company_id=company.id,leave_request_id=leave.id,
            allocations=[dict(account_id=account.id,bucket='from_2024',days=D(10))],
            request_key='SYNTHETIC-leave-allocation',source_reference='SYNTHETIC actual leave order',actor_id=creator.id)
        await approve_leave_request(db,company_id=company.id,leave_request_id=leave.id,approved_by=reviewer.id)
        vacation=await calculate_vacation_from_history(db,company_id=company.id,leave_request_id=leave.id,calculated_by=creator.id)
        assert vacation.vacation_pay_amount==1000 and vacation.average_daily_amount==100
        assert vacation.reference_period_start==date(2026,2,1) and vacation.reference_period_end==date(2026,8,31)
        retained_sources=list((await db.scalars(select(PayrollVacationCalculationSource).where(
            PayrollVacationCalculationSource.company_id==company.id,
            PayrollVacationCalculationSource.vacation_calculation_id==vacation.id))).all())
        assert {row.source_id for row in retained_sources}=={row.id for row in histories}
        assert all(row.source_type=='earnings_history' for row in retained_sources)
        # The approved leave creates real system attendance for September1-10.
        # The remaining working days receive actual start/end timestamps.
        for day in range(11,31):
            current=date(2026,9,day)
            if current.weekday()>4:continue
            await create_attendance(db,company_id=company.id,created_by=creator.id,data=AttendanceCreate(
                employment_contract_id=contract.id,work_date=current,status='present',
                actual_start_at=datetime(2026,9,day,9,tzinfo=ZoneInfo('Europe/Kyiv')),
                actual_end_at=datetime(2026,9,day,17,tzinfo=ZoneInfo('Europe/Kyiv'))))
        inputs=await create_payroll_input(db,company_id=company.id,payroll_period_id=period.id,
            created_by=creator.id,data=PayrollInputCreate(employment_contract_id=contract.id))
        assert inputs.monthly_norm_minutes==10560 and inputs.worked_minutes==6720
        closed=await finalize_payroll_period(db,company_id=company.id,payroll_period_id=period.id,finalized_by=creator.id)
        assert closed.status=='finalized' and closed.finalized_by==creator.id and closed.finalized_at is not None
        slices=list((await db.scalars(select(PayrollInputSalarySlice).where(PayrollInputSalarySlice.payroll_input_id==inputs.id))).all())
        assert sum(row.worked_minutes for row in slices)==6720
        calculation=await calculate_payroll_input(db,company_id=company.id,payroll_input_id=inputs.id,calculated_by=creator.id)
        earning_lines=list((await db.scalars(select(PayrollCalculationLine).where(
            PayrollCalculationLine.payroll_calculation_id==calculation.id))).all())
        assert {row.line_type:row.amount for row in earning_lines}=={'salary':D(14000),'vacation_pay':D(1000)}
        assert calculation.gross_amount==15000
        for component,rate in [(Component.PERSONAL_INCOME_TAX,D('.18')),
                (Component.MILITARY_LEVY,D('.05')),(Component.UNIFIED_SOCIAL_CONTRIBUTION,D('.22'))]:
            await create_statutory_rate(db,company_id=company.id,component=component,rate=rate,
                effective_from=date(2026,1,1),effective_to=None,actor_user_id=creator.id)
        case=Row(company=company,creator=creator,employee=employee,contract=contract,reviewer=reviewer,
            period=period,calculations=[calculation])
        await financial_setup(db,case,paid=True)
        binding=await db.scalar(select(Binding).where(Binding.calculation_id==calculation.id,Binding.company_id==company.id))
        decision=await db.get(Decision,binding.decision_id);original=deepcopy(decision.source_snapshot)
        assert {row['classification'] for row in original['incomes']}=={'salary','leave'}
        assert case.results[0].net_amount==11550 and case.results[0].employer_contribution_amount==3300
        await prepare_report(db,case)
        out=await persist(db,case);await db.commit()
        artifact=await read_regulatory_artifact(db,company_id=company.id,artifact_id=out['id'])
        xml=ET.fromstring(bytes(artifact.xml_bytes))
        assert D(xml.findtext('DECLARBODY/R01G03A'))==D(xml.findtext('DECLARBODY/R01G03'))==15000
        assert D(xml.findtext('DECLARBODY/R01G04A'))==2700
        absence=next(row for row in artifact.source_snapshot['income_classification_bindings'] if row['line_type']=='vacation_pay')
        assert absence['native_source']['native_source_id']==vacation.id
        assert len(absence['earned_days'])==10 and sum(D(row['amount']) for row in absence['earned_days'])==1000
        assert artifact.source_snapshot['period']['status']=='finalized'
        assert D(artifact.source_snapshot['paid_income']['totals'][str(employee.id)])==15000
        assert (await persist(db,case))['id']==out['id']
        assert (await db.get(Decision,decision.id,populate_existing=True)).source_snapshot==original
        assert (await db.get(PayrollPeriod,period.id,populate_existing=True)).status=='finalized'
        assert out['official_generation']=='BLOCKED' and not out['statutory_mapping_approved']
