"""Financial release checks with verified synthetic records on disposable PostgreSQL."""
from copy import deepcopy
from datetime import date
from decimal import Decimal as D
import os
from types import SimpleNamespace

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.leave_request import LeaveRequest
from app.models.payroll import PayrollCalculationLine, PayrollPeriod
from app.services.payroll_disbursement_service import PayrollDisbursementSourceStateError
from app.services.payroll_sick_allocation import sick_period_amount
from app.services.payroll_sick_history_service import calculate_sick_from_history
from app.services.payroll_sick_mixed_release import require_releasable_sick_payment, require_releasable_sick_source
from test_employee_foundation import employee_engine
from test_payroll_average_classification import month
from test_payroll_sick_first_day import setup_first_day

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.getenv('RUN_POSTGRES_E2E') != '1', reason='Disposable PostgreSQL required')]


def _copy(source):
    return SimpleNamespace(**{c.name: deepcopy(getattr(source, c.name)) for c in source.__table__.columns})


@pytest.mark.parametrize('period,salary,daily,last,total', [
    (1, D(152200), D('5000'), D('5000'), D('155000')),
    (3, D(200000), D('5681.34'), D('2499.80'), D('172940')),
])
async def test_joint_release_continuation_counts_actual_prior_use_once(
        employee_engine, period, salary, daily, last, total):
    async with AsyncSession(employee_engine, expire_on_commit=False) as db:
        co, user, contract, rate, leave, evidence = await setup_first_day(
            db, salary=salary, hire=date(2026, period, 1))
        leave.end_date = date(2026, period, 28)
        await db.flush()
        args = dict(company_id=co.id, insurance_evidence_id=evidence.id, calculated_by=user.id)
        first = await calculate_sick_from_history(db, **args, leave_request_id=leave.id)
        continued = LeaveRequest(company_id=co.id, employment_contract_id=contract.id,
            leave_type='sick', status='approved', start_date=date(2026, period, 29),
            end_date=date(2026, period, 31), requested_by=user.id, approved_by=user.id, approved_at=leave.approved_at)
        db.add(continued)
        rate.amount = D(30440)  # The continuation uses the frozen rate, never this edit.
        await db.flush()
        second = await calculate_sick_from_history(db, **args, leave_request_id=continued.id)
        await db.flush()
        await db.refresh(first)
        await db.refresh(second)
        assert first.employer_amount == daily * 5 and first.insurer_amount == daily * 23
        assert second.employer_amount == 0 and second.insurer_amount == daily * 2 + last
        assert first.sick_pay_amount + second.sick_pay_amount == total
        await require_releasable_sick_source(db, second)
        await require_releasable_sick_source(db, first)
        altered = _copy(second)
        altered.insurance_assessment['daily_allocation'][-1]['amount'] = str(last + D('.01'))
        altered.sick_pay_amount += D('.01')
        altered.insurer_amount += D('.01')
        with pytest.raises(ValueError, match='daily financing or shared monthly ceiling'):
            await require_releasable_sick_source(db, altered)
        await db.refresh(second)
        assert D(second.insurance_assessment['daily_allocation'][-1]['amount']) == last


@pytest.mark.parametrize('defect', ['payer', 'month', 'wage', 'ceiling', 'limit'])
async def test_joint_release_rejects_reconciled_but_wrong_dated_distribution(employee_engine, defect):
    async with AsyncSession(employee_engine, expire_on_commit=False) as db:
        co, user, _, _, leave, evidence = await setup_first_day(db)
        row = await calculate_sick_from_history(db, company_id=co.id, leave_request_id=leave.id,
            calculated_by=user.id, insurance_evidence_id=evidence.id)
        await db.refresh(row)
        before = deepcopy(row.insurance_assessment)
        await require_releasable_sick_source(db, row)
        altered = _copy(row)
        items = altered.insurance_assessment['daily_allocation']
        if defect == 'payer':
            items[0]['payer'], items[5]['payer'] = 'insurer', 'employer'
        elif defect == 'month':
            items[0]['amount'], items[3]['amount'] = '999.99', '1000.01'
        elif defect == 'wage':
            altered.eligible_earnings += D('.01')
        elif defect == 'ceiling':
            altered.insurance_assessment['monthly_maximum'] = '172940.01'
        else:
            altered.limited_service_rule_applied = True
        assert sick_period_amount(altered, leave, leave.start_date, leave.end_date) == (7, D(7000))
        with pytest.raises(ValueError, match='[Rr]eplacement'):
            await require_releasable_sick_source(db, altered)
        await db.refresh(row)
        assert row.insurance_assessment == before


@pytest.mark.parametrize('column,wrong', [('quantity', 3), ('amount', D('3999.99'))])
async def test_joint_release_payment_reconciles_real_period_line(employee_engine, column, wrong):
    async with AsyncSession(employee_engine, expire_on_commit=False) as db:
        co, user, contract, _, leave, evidence = await setup_first_day(db)
        sick = await calculate_sick_from_history(db, company_id=co.id, leave_request_id=leave.id,
            insurance_evidence_id=evidence.id, calculated_by=user.id)
        _, calculation = await month(db, co, user, contract, 4000)
        period = await db.get(PayrollPeriod, calculation.payroll_period_id)
        period.month, period.start_date, period.end_date = 10, date(2026, 10, 1), date(2026, 10, 31)
        line = PayrollCalculationLine(company_id=co.id, payroll_calculation_id=calculation.id, line_no=2,
            line_type='sick_pay', quantity=4, rate=1000, amount=4000, currency_code='UAH',
            source_sick_leave_calculation_id=sick.id)
        db.add(line)
        await db.flush()
        args = (db, co.id, calculation.id, PayrollDisbursementSourceStateError)
        await require_releasable_sick_payment(*args)
        setattr(line, column, wrong)
        await db.flush()
        await db.refresh(line)
        assert getattr(line, column) == wrong
        with pytest.raises(PayrollDisbursementSourceStateError, match='dated funding'):
            await require_releasable_sick_payment(*args)
        await db.refresh(sick)
        assert sick.sick_pay_amount == D(7000)
