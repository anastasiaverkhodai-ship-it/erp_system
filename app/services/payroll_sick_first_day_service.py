"""Documented monthly salary substitution under Procedure 1266 p5/p28."""
from datetime import timedelta
from decimal import Decimal as D
from sqlalchemy import select, or_
from app.models.employee_salary_rate import EmployeeSalaryRate
from app.services.employment_event_service import employment_state_on
from app.services.payroll_sick_leave_service import PayrollSickLeaveDerivationError


async def first_day_salary_basis(db, *, company_id, contract, case_start, limited, _documented_empty_reference=None, _completed_reference=False, _minimum_wage_evidence=None, _verified_percent=100):
    state = await employment_state_on(db, company_id=company_id, contract_id=contract.id, on_date=case_start)
    if not state['employed'] or (_documented_empty_reference is None and state['terms']['start_date'] != case_start.isoformat()):
        raise PayrollSickLeaveDerivationError('Replacement salary requires incapacity on the employment start date')
    if _documented_empty_reference is not None:
        start,end=_documented_empty_reference
        if _completed_reference:
            from app.services.payroll_excluded_insurance_reference_service import reference_window
            valid=(start,end)==reference_window(contract,case_start) and state['terms']['start_date']==contract.start_date.isoformat()
        else:
            valid=start==contract.start_date and state['terms']['start_date']==start.isoformat() and end==case_start-timedelta(days=1)
        if not valid or start>end:
            raise PayrollSickLeaveDerivationError('Replacement salary requires the documented excluded employment interval')
    arrangement = state['terms']['work_arrangement']
    if arrangement not in {'full_time', 'part_time'}:
        raise PayrollSickLeaveDerivationError('A known contractual work arrangement is required')
    # Monthly rates in this ERP are the employee's contractual amount for
    # their own scheduled month (_derive_monthly_salary_amount). A part-time
    # rate already represents the agreed portion; do not scale it a second time.
    rates = list((await db.scalars(select(EmployeeSalaryRate).where(
        EmployeeSalaryRate.company_id == company_id,
        EmployeeSalaryRate.employment_contract_id == contract.id,
        EmployeeSalaryRate.effective_from <= case_start,
        or_(EmployeeSalaryRate.effective_to.is_(None), EmployeeSalaryRate.effective_to >= case_start)))).all())
    minimum=False
    if not rates and _minimum_wage_evidence is not None:
        from types import SimpleNamespace
        from app.services.payroll_minimum_insurance_salary_service import reviewed_minimum_salary
        amount,evidence_id=await reviewed_minimum_salary(db,evidence=_minimum_wage_evidence,contract=contract,case_start=case_start)
        rate=SimpleNamespace(amount=amount,id=evidence_id)
        minimum=True
    else:
        if len(rates) != 1 or rates[0].rate_type != 'monthly' or rates[0].currency_code != 'UAH':
            raise PayrollSickLeaveDerivationError('First-day benefit requires one effective monthly UAH salary rate')
        if _minimum_wage_evidence is not None:
            raise PayrollSickLeaveDerivationError('Minimum-wage proof conflicts with an established salary rate')
        rate = rates[0]
    # January crosses the known 2025/2026 maximum-base boundary. Until that
    # no-reference-period edge is verified, accept only amounts for which
    # either maximum gives exactly the same daily and monthly result.
    if _documented_empty_reference is None and case_start.month == 1:
        from app.services.payroll_sick_replacement_limits import require_january_reference_invariance
        require_january_reference_invariance(amount=rate.amount, limited=limited, percent=_verified_percent)
    limit_reference_end = _documented_empty_reference[1] if _documented_empty_reference else case_start.replace(day=1) - timedelta(days=1)
    return dict(reference_period_start=_documented_empty_reference[0] if _documented_empty_reference else None,
        reference_period_end=_documented_empty_reference[1] if _documented_empty_reference else None,
        limit_reference_end=limit_reference_end,
        eligible_earnings=rate.amount, eligible_days=D('30.44'),
        basis_method=('documented_no_earnings_minimum_wage' if _documented_empty_reference else 'first_day_minimum_wage') if minimum else ('documented_no_earnings_monthly_salary' if _documented_empty_reference else 'first_day_monthly_salary'),
        sources=[dict(source_type='replacement_minimum_wage_evidence' if minimum else 'replacement_salary_rate', source_id=rate.id,
            source_period_start=None, source_period_end=None,
            earnings_amount=rate.amount, eligible_days=D('30.44'),
            source_reference=f'{"Documented minimum-wage share" if minimum else "Contractual"} {arrangement} monthly payable salary at {case_start.isoformat()}; divisor 30.44')])
