"""Upper mixed ranges on PostgreSQL. All employers and documents are synthetic."""
from copy import deepcopy
from datetime import date
from decimal import Decimal as D
import os
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.employee import Employee
from app.models.payroll_sick_leave import PayrollSickLeaveCalculation as Sick
from app.schemas.payroll_insurance_evidence import InsuranceEvidenceCreate
from app.services.payroll_insurance_evidence_service import create_insurance_evidence, review_insurance_evidence
from app.services.payroll_sick_allocation import sick_period_amount
from app.services.payroll_sick_history_service import calculate_sick_from_history
from app.services.payroll_sick_leave_service import PayrollSickLeaveDerivationError
from app.services.payroll_sick_limit_review import SickLimitReviewRequired
from app.services.payroll_sick_mixed_release import require_releasable_sick_source
from test_employee_foundation import employee_engine
from test_payroll_external_replacement_proof import other_job
from test_payroll_internal_sick_salary_postgresql import additional_first_day_job
from test_payroll_sick_first_day import setup_first_day


pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.getenv('RUN_POSTGRES_E2E') != '1', reason='Disposable PostgreSQL required')]


async def _verified(db, co, user, old, leave, months, packet=None):
    values = {name: getattr(old, name) for name in InsuranceEvidenceCreate.model_fields}
    values.update(request_key='SYNTHETIC-upper-limit', total_service_months=months, external_employment=packet)
    evidence = await create_insurance_evidence(db, company_id=co.id,
        data=InsuranceEvidenceCreate(**values), created_by=user.id)
    await review_insurance_evidence(db, company_id=co.id, evidence_id=evidence.id,
        reviewed_by=old.reviewed_by, approved=True)
    return dict(company_id=co.id, leave_request_id=leave.id, insurance_evidence_id=evidence.id, calculated_by=user.id)


async def _mixed_external(db, *, observed='17696.00', months=72, salary=D('155244'), recent=D(12)):
    co, user, contract, _, leave, old = await setup_first_day(db, salary=salary, recent=recent)
    contract.employment_kind = 'external_secondary'
    employee = await db.get(Employee, contract.employee_id)
    employee.tax_number = '1234567890'
    await db.flush()
    packet = other_job(contract.id)
    cert = packet['certificates'][0]
    # One full reference month for the other job, with a documented separate
    # average of 500. The current case-month statement is not added to August.
    cert['employed_from'] = '2026-08-01'
    cert['months'] = [dict(month='2026-08-01', contribution_bearing_earnings='15500.00')]
    cert['case_month']['amount'] = observed
    args = await _verified(db, co, user, old, leave, months, packet)
    return leave, args


@pytest.mark.parametrize('months,recent,daily', [(72, 12, '3570.00'), (120, 5, '284.07')])
async def test_external_mixed_actual_earnings_on_exact_month_boundary(employee_engine, months, recent, daily):
    async with AsyncSession(employee_engine, expire_on_commit=False) as db:
        leave, args = await _mixed_external(db, months=months, recent=D(recent))
        row = await calculate_sick_from_history(db, **args)
        await db.flush()
        await db.refresh(row)
        month, = row.insurance_assessment['external_employment']['monthly_basis']
        proof = month['payment_bound']
        assert D(month['own_monthly_salary']) == 155244
        assert D(month['own_daily_average']) == 5100
        assert D(month['other_job_daily_averages']) == 500
        assert (5100 + 500) * 31 > 172940
        assert proof['own_daily_benefit'] == daily
        assert D(proof['payment_upper_31_days']) == (D(daily) + 500) * 31 < 172940
        assert row.employer_amount == D(daily) * 5 and row.insurer_amount == D(daily) * 2
        assert sick_period_amount(row, leave, date(2026, 9, 1), date(2026, 9, 30)) == (3, D(daily) * 3)
        assert sick_period_amount(row, leave, date(2026, 10, 1), date(2026, 10, 31)) == (4, D(daily) * 4)
        await require_releasable_sick_source(db, row)
        assert (await calculate_sick_from_history(db, **args)).id == row.id
        altered = SimpleNamespace(**{col.name: deepcopy(getattr(row, col.name)) for col in row.__table__.columns})
        altered.insurance_assessment['external_employment']['monthly_basis'][0]['payment_bound']['maximum'] = '172940.01'
        with pytest.raises(ValueError, match='verified employer'):
            await require_releasable_sick_source(db, altered)
        await db.commit()
        await db.refresh(row)
        assert row.insurance_assessment['external_employment']['monthly_basis'][0]['payment_bound'] == proof


@pytest.mark.parametrize('options,reason', [
    ({'observed': '17696.01'}, '2026-09'),
    ({'months': 120}, 'Combined first-day'),
    ({'salary': D('158288'), 'observed': '10000.00'}, 'Combined first-day'),
])
async def test_external_upper_range_still_checks_gross_daily_monthly_and_observed(employee_engine, options, reason):
    async with AsyncSession(employee_engine, expire_on_commit=False) as db:
        _, args = await _mixed_external(db, **options)
        with pytest.raises(PayrollSickLeaveDerivationError, match=reason):
            await calculate_sick_from_history(db, **args)
        assert await db.scalar(select(func.count()).select_from(Sick)) == 0


@pytest.mark.parametrize('reverse', [False, True])
async def test_january_two_contracts_both_directions_preserve_actual_payers(employee_engine, reverse):
    async with AsyncSession(employee_engine, expire_on_commit=False) as db:
        co, user, primary, _, leave, old = await setup_first_day(
            db, salary=D('15220'), hire=date(2026, 1, 1))
        leave.end_date = date(2026, 1, 31)
        _, rate, second = await additional_first_day_job(db, co, user, primary, leave)
        rate.amount = D('143068')
        await db.flush()
        args = await _verified(db, co, user, old, leave, 72)
        result = {}
        for cert in ((second, leave) if reverse else (leave, second)):
            result[cert.id] = await calculate_sick_from_history(db, **dict(args, leave_request_id=cert.id))
        first, other = result[leave.id], result[second.id]
        await db.refresh(first)
        await db.refresh(other)
        assert first.daily_benefit_amount == 350 and other.daily_benefit_amount == 3290
        assert first.employer_amount + other.employer_amount == 3640 * 5
        assert first.insurer_amount + other.insurer_amount == 3640 * 26
        snapshot = other.insurance_assessment['internal_salary_basis']
        assert D(snapshot['combined_average']) * 31 == 161200 > 160000
        assert D(snapshot['monthly_source_proof']['nominal_monthly_total']) == 158288
        assert D(snapshot['payment_bound']['payment_upper_31_days']) == 3790 * 31
        assert snapshot['payment_bound']['maximum'] == '160000.00'
        await require_releasable_sick_source(db, first)
        await require_releasable_sick_source(db, other)
        altered = SimpleNamespace(**{c.name: deepcopy(getattr(other, c.name)) for c in other.__table__.columns})
        del altered.insurance_assessment['internal_salary_basis']['payment_bound']
        with pytest.raises(ValueError):
            await require_releasable_sick_source(db, altered)
        assert first.sick_pay_amount + other.sick_pay_amount == 112840
        await db.commit()


@pytest.mark.parametrize('salary,daily_changes', [('158000', False), ('180000', True)])
async def test_january_explains_binding_alternatives_without_creating_amount(employee_engine, salary, daily_changes):
    async with AsyncSession(employee_engine, expire_on_commit=False) as db:
        co, user, _, _, leave, proof = await setup_first_day(db, salary=D(salary), hire=date(2026, 1, 1))
        with pytest.raises(SickLimitReviewRequired) as error:
            await calculate_sick_from_history(db, company_id=co.id, leave_request_id=leave.id,
                calculated_by=user.id, insurance_evidence_id=proof.id)
        source = error.value.review
        assert source['status'] == 'BLOCKED' and source['code'] == 'FIRST_DAY_JANUARY_REFERENCE'
        old, new = source['alternatives']
        assert (old['daily'] != new['daily']) == daily_changes
        assert old['full_31_days'] == '160000.00' and D(new['full_31_days']) > 160000
        assert await db.scalar(select(func.count()).select_from(Sick)) == 0
