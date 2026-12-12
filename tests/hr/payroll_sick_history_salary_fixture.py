"""Frozen earnings for August's salary, paid absence and supplement tests."""
from datetime import UTC, date, datetime
from decimal import Decimal

from app.models.employee_salary_rate import EmployeeSalaryRate
from app.models.payroll import (
    PayrollCalculation, PayrollCalculationLine, PayrollInput,
    PayrollInputSalarySlice, PayrollPeriod,
)
from app.services.payroll_calculation_service import derive_gross_calculation
from app.services.payroll_correction_historical_salary_proof import (
    verify_historical_salary_sources,
)


async def sick_history_month(db, company, user, contract, *, salary_only=False):
    # Hourly pay starts after the documented absence in each example.
    # Both scenarios reconcile to 31 hours at 100 UAH per hour.
    start, end = date(2026, 8, 5 if salary_only else 10), date(2026, 8, 31)
    period = PayrollPeriod(
        company_id=company.id, year=2026, month=8,
        start_date=date(2026, 8, 1), end_date=end, status='finalized',
        created_by=user.id, finalized_by=user.id, finalized_at=datetime.now(UTC),
    )
    rate = EmployeeSalaryRate(
        company_id=company.id, employment_contract_id=contract.id,
        rate_type='hourly', amount=Decimal('100.00'), currency_code='UAH',
        effective_from=start, effective_to=end, created_by=user.id,
    )
    db.add_all([period, rate])
    await db.flush()
    source = PayrollInput(
        company_id=company.id, payroll_period_id=period.id,
        employment_contract_id=contract.id, created_by=user.id,
        scheduled_minutes=1860, worked_minutes=1860,
        leave_days=0 if salary_only else 3, sick_days=0 if salary_only else 2,
    )
    db.add(source)
    await db.flush()
    part = PayrollInputSalarySlice(
        company_id=company.id, payroll_input_id=source.id, salary_rate_id=rate.id,
        salary_rate_type=rate.rate_type, salary_rate_amount=rate.amount,
        currency_code=rate.currency_code, effective_from=start, effective_to=end,
        scheduled_minutes=source.scheduled_minutes, worked_minutes=source.worked_minutes,
    )
    db.add(part)
    await db.flush()
    currency, salary, lines = derive_gross_calculation(
        period=period, payroll_input=source, salary_slices=[part],
    )
    assert currency == 'UAH' and salary == Decimal('3100.00') and len(lines) == 1
    # The calling tests add the original vacation, sickness and bonus lines.
    total = salary
    if not salary_only:
        total += Decimal('300') + Decimal('200') + Decimal('500') + Decimal('100')
        assert total == Decimal('4200.00')
    calc = PayrollCalculation(
        company_id=company.id, payroll_period_id=period.id, payroll_input_id=source.id,
        employment_contract_id=contract.id, gross_amount=total,
        currency_code=currency, calculated_by=user.id,
    )
    db.add(calc)
    await db.flush()
    db.add(PayrollCalculationLine(
        company_id=company.id, payroll_calculation_id=calc.id, **lines[0],
    ))
    await db.flush()
    proof = await verify_historical_salary_sources(
        db, company_id=company.id, employment_contract_id=contract.id,
        payroll_input_id=source.id, payroll_calculation_id=calc.id,
    )
    assert proof['historical_salary_rate_references_verified'] is True
    assert proof['salary_slice_count'] == proof['salary_line_count'] == 1
    return source, calc
