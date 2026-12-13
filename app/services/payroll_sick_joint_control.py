"""Replay a retained replacement schedule before a new financial commitment."""
from datetime import date, timedelta
from decimal import Decimal as D

from sqlalchemy import select

from app.models.employment_contract import EmploymentContract
from app.models.leave_request import LeaveRequest
from app.models.payroll_sick_leave import PayrollSickLeaveCalculation as Sick
from app.services.payroll_sick_allocation import (
    allocate_sick_days, daily_benefit, effective_sick_leave, maximum_contribution_base, sick_period_amount,
)
from app.services.payroll_sick_child_care_service import CHILD_CARE_CASE_CODES
from app.services.payroll_sick_replacement_limits import require_january_reference_invariance
from app.services.payroll_sick_revision_service import current_sick_calculation_filter


async def _usage(db, source, employee_id, start, end):
    """Get two bounds without assigning a priority to simultaneous contracts."""
    rows = (await db.execute(select(Sick, LeaveRequest)
        .join(LeaveRequest, (LeaveRequest.company_id == Sick.company_id)
              & (LeaveRequest.id == Sick.leave_request_id))
        .join(EmploymentContract, (EmploymentContract.company_id == Sick.company_id)
              & (EmploymentContract.id == Sick.employment_contract_id))
        .where(Sick.company_id == source.company_id, EmploymentContract.employee_id == employee_id,
               current_sick_calculation_filter(), LeaveRequest.status == 'approved'))).all()
    prior, all_other = {}, {}
    found = False
    for other, leave in rows:
        if other.leave_request_id == source.leave_request_id:
            found = (other.id == source.id and other.employment_contract_id == source.employment_contract_id
                     and leave.employment_contract_id == source.employment_contract_id and leave.leave_type == 'sick')
            continue
        interval = effective_sick_leave(other, leave)
        if interval.end_date < start.replace(day=1) or interval.start_date.replace(day=1) > end:
            continue
        if (other.benefit_case_code not in {'ORDINARY_TEMPORARY_INCAPACITY', *CHILD_CARE_CASE_CODES.values()}
                or leave.leave_type != 'sick' or leave.employment_contract_id != other.employment_contract_id):
            raise ValueError('Unverified combined sick-pay source')
        if (other.employment_contract_id == source.employment_contract_id
                and interval.end_date >= start and interval.start_date <= end):
            raise ValueError('Overlapping sick certificates within one contract')
        month = start.replace(day=1)
        while month <= end:
            key = month.strftime('%Y-%m')
            following = (month.replace(day=28) + timedelta(days=4)).replace(day=1)
            _, used = sick_period_amount(other, interval, month, following - timedelta(days=1))
            all_other[key] = all_other.get(key, D(0)) + used
            if interval.end_date < start:
                prior[key] = prior.get(key, D(0)) + used
            month = following
    if not found:
        raise ValueError('Replacement needs a current approved sick certificate')
    return prior, all_other


async def require_joint_replacement_schedule(db, source, evidence, basis):
    from app.services.payroll_sick_history_service import service_percentage

    saved = source.insurance_assessment
    minimum = basis['basis_method'].endswith('_minimum_wage')
    expected_type = 'replacement_minimum_wage_evidence' if minimum else 'replacement_salary_rate'
    wages = [s for s in basis['sources'] if s['source_type'] in {
        'replacement_salary_rate', 'replacement_minimum_wage_evidence'}]
    if (len(wages) != 1 or wages[0]['source_type'] != expected_type
            or wages[0]['source_period_start'] is not None or wages[0]['source_period_end'] is not None
            or wages[0]['earnings_amount'] != source.eligible_earnings or wages[0]['eligible_days'] != D('30.44')
            or source.eligible_earnings <= 0
            or (basis['basis_method'].startswith('first_day_') != (source.reference_period_start is None))
            or [s['source_id'] for s in basis['sources'] if s['source_type'] == 'insurance_service_evidence'] != [evidence.id]):
        raise ValueError('Retained replacement salary or insurance evidence does not reconcile')
    # A transient correction preview has just been derived with explicit chain
    # exclusions. It must not be replayed against the rows it will replace.
    if source.id is None:
        return
    start = date.fromisoformat(saved['certificate_dates']['start'])
    end = date.fromisoformat(saved['certificate_dates']['end'])
    if not date(2026, 1, 1) <= evidence.case_start <= start <= end <= date(2026, 12, 31):
        raise ValueError('Unverified replacement schedule interval')
    care = evidence.child_care
    case = CHILD_CARE_CASE_CODES[care['category']] if care else 'ORDINARY_TEMPORARY_INCAPACITY'
    percent = service_percentage(evidence.total_service_months, evidence.service_days, evidence.entitlement)
    if care and care.get('chornobyl_child_document'):
        percent = D(100)
    limited = evidence.recent_service_months < 6
    daily, maximum = daily_benefit(earnings=source.eligible_earnings, days=source.eligible_days,
        percent=percent, reference_end=basis['limit_reference_end'], limited=limited)
    if (case != source.benefit_case_code or limited != source.limited_service_rule_applied
            or saved['limited_service'] is not limited or source.benefit_percent != percent
            or D(saved['benefit_percent']) != percent or source.daily_benefit_amount != daily
            or D(saved['monthly_maximum']) != maximum or saved['rule_version'] != source.rule_version):
        raise ValueError('Retained replacement benefit differs from verified service or ceiling')
    ceilings = {maximum}
    if evidence.case_start.month == 1 and source.reference_period_start is None:
        require_january_reference_invariance(amount=source.eligible_earnings, limited=limited, percent=percent)
        ceilings.add(maximum_contribution_base(evidence.case_start))
    # Later actual amounts count in the aggregate check only. They cannot
    # justify a reduction to an earlier certificate. If both extremes agree,
    # no ordering of the concurrent benefits changes this retained schedule.
    usage = await _usage(db, source, evidence.employee_id, start, end)
    for spent in usage:
        for ceiling in ceilings:
            expected = allocate_sick_days(start=start, end=end, case_start=evidence.case_start,
                daily=daily, maximum=ceiling, previous=spent, employer_paid_days=0 if care else 5)
            if any(value > ceiling for value in spent.values()) or expected != saved['daily_allocation']:
                raise ValueError('Replacement daily financing or shared monthly ceiling needs correction or review')
    days, _ = sick_period_amount(source, source, start, end)
    employer = sum(item['payer'] == 'employer' for item in saved['daily_allocation'])
    if (days, employer, days - employer) != (source.sick_days, source.employer_days, source.insurer_days):
        raise ValueError('Replacement financing days differ from the certificate')
