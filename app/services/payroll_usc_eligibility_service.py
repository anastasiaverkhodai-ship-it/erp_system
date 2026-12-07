"""Determine the ordinary primary-employment USC floor for a partial month.

A complete calendar month qualifies directly. For a partial calendar month the
schedule and attendance must prove that every scheduled working day was worked.
The first/last assigned schedule supplies the month norm outside employment,
as in payroll_input_service._derive_monthly_norm; no Mon-Fri assumption is made.
"""
from datetime import timedelta


async def qualifies_for_monthly_usc_floor(db, *, company_id, period, contract, calculation=None):
    if (contract.start_date <= period.start_date and
            (contract.end_date is None or contract.end_date >= period.end_date)):
        return True
    from app.services.payroll_input_service import (
        _load_schedule_assignments, _load_schedule_days, _load_attendance,
        _assignment_for_day, _scheduled_minutes_for_day,
    )
    from app.services.payroll_statutory_service import PayrollStatutoryValidationError
    assignments = sorted(await _load_schedule_assignments(db, company_id=company_id,
        employment_contract_id=contract.id, date_from=period.start_date,
        date_to=period.end_date), key=lambda row: row.effective_from)
    if not assignments:
        raise PayrollStatutoryValidationError(
            'Partial-month USC eligibility requires a verified work schedule')
    days = await _load_schedule_days(db, company_id=company_id,
        schedule_ids={row.work_schedule_id for row in assignments})
    attendance = await _load_attendance(db, company_id=company_id,
        employment_contract_id=contract.id, date_from=period.start_date,
        date_to=period.end_date)
    # Use the selected immutable revision, never a later correction's view.
    corrected_minutes = {}
    if calculation is not None:
        if (calculation.company_id != company_id or
                calculation.employment_contract_id != contract.id or
                calculation.payroll_period_id != period.id):
            raise PayrollStatutoryValidationError('USC attendance revision ownership mismatch')
        corrected_minutes = ((calculation.minimum_wage_assessment or {})
            .get('correction_basis', {}).get('payload', {}).get('attendance_day_minutes', {}))
    current = period.start_date
    working_days = 0
    while current <= period.end_date:
        assignment = _assignment_for_day(assignments, current)
        employed = current >= contract.start_date and (
            contract.end_date is None or current <= contract.end_date)
        if assignment is None:
            if current < contract.start_date:
                assignment = assignments[0]
            elif contract.end_date and current > contract.end_date:
                assignment = assignments[-1]
            else:
                raise PayrollStatutoryValidationError('Gap in USC employment schedule')
        schedule_day = days.get((assignment.work_schedule_id, current.isoweekday()))
        minutes = _scheduled_minutes_for_day(schedule_day) if schedule_day else 0
        if minutes > 0:
            working_days += 1
            record = attendance.get(current)
            worked = corrected_minutes.get(current.isoformat(), record.worked_minutes if record else 0)
            if not employed or worked < minutes:
                return False
        current += timedelta(days=1)
    return working_days > 0


async def validate_primary_month_scope(
    db, *, company_id, period, contracts, calculations_by_contract,
):
    """Validate the primary-contract union without requiring work schedules."""
    from app.services.payroll_revision_service import require_current_calculation
    from app.services.payroll_statutory_service import PayrollStatutoryValidationError as Error

    if period.company_id != company_id or period.end_date < period.start_date:
        raise Error('USC employee month ownership or date range mismatch')
    contracts = list(contracts)
    employee_id = contracts[0].employee_id if contracts else None
    seen = set()
    for contract in contracts:
        if (contract.company_id != company_id or contract.employee_id != employee_id
                or contract.employment_kind != 'primary' or contract.status == 'cancelled'):
            raise Error('USC primary contracts must belong to one employee and company')
        if contract.id is None or contract.id in seen:
            raise Error('Duplicate or unsaved primary contract in USC employee month')
        seen.add(contract.id)
        if (contract.start_date > period.end_date
                or (contract.end_date is not None and (
                    contract.end_date < contract.start_date
                    or contract.end_date < period.start_date))):
            raise Error('Primary contract does not cover the USC employee month')
        calculation = calculations_by_contract.get(contract.id)
        if (calculation is None or calculation.company_id != company_id
                or calculation.employment_contract_id != contract.id
                or calculation.payroll_period_id != period.id):
            raise Error('USC attendance revision ownership mismatch')
    ordered = sorted(contracts, key=lambda contract: (contract.start_date, contract.id))
    previous_end = None
    for contract in ordered:
        start = max(period.start_date, contract.start_date)
        end = min(period.end_date, contract.end_date or period.end_date)
        if previous_end is not None and start <= previous_end:
            raise Error('Overlapping primary contracts in USC employee month')
        previous_end = end
        await require_current_calculation(
            db, calculation=calculations_by_contract[contract.id], error_type=Error,
        )
    return ordered


async def qualifies_for_employee_monthly_usc_floor(
    db, *, company_id, period, contracts, calculations_by_contract,
):
    """Prove a complete calendar/work month across successive primary contracts.

    Contract and revision checks precede the full-calendar shortcut. Gaps use
    both adjacent schedules: conflicting working-day classifications cannot
    establish the employee's monthly norm. Attendance overrides come only from
    the selected current calculation for the contract that owns that day.
    """
    ordered = await validate_primary_month_scope(
        db, company_id=company_id, period=period, contracts=contracts,
        calculations_by_contract=calculations_by_contract,
    )
    if not ordered:
        return False
    intervals = [(max(period.start_date, contract.start_date),
                  min(period.end_date, contract.end_date or period.end_date), contract)
                 for contract in ordered]
    covered_until = period.start_date
    for start, end, _ in intervals:
        if start != covered_until:
            break
        covered_until = end + timedelta(days=1)
    if covered_until > period.end_date:
        return True

    from app.services.payroll_input_service import (
        PayrollInputDerivationError, _load_schedule_assignments, _load_schedule_days,
        _load_attendance, _assignment_for_day, _scheduled_minutes_for_day,
    )
    from app.services.payroll_statutory_service import PayrollStatutoryValidationError as Error

    def assignment_for(assignments, day):
        try:
            assignment = _assignment_for_day(assignments, day)
        except PayrollInputDerivationError as exc:
            raise Error(str(exc)) from exc
        if assignment is None:
            raise Error('Gap in USC employment schedule')
        return assignment

    contexts = []
    schedule_ids = set()
    for start, end, contract in intervals:
        assignments = sorted(await _load_schedule_assignments(
            db, company_id=company_id, employment_contract_id=contract.id,
            date_from=period.start_date, date_to=period.end_date,
        ), key=lambda row: (row.effective_from, row.id))
        if not assignments:
            raise Error('Partial-month USC eligibility requires a verified work schedule')
        attendance = await _load_attendance(
            db, company_id=company_id, employment_contract_id=contract.id,
            date_from=period.start_date, date_to=period.end_date,
        )
        calculation = calculations_by_contract[contract.id]
        corrected_minutes = ((calculation.minimum_wage_assessment or {})
            .get('correction_basis', {}).get('payload', {}).get('attendance_day_minutes', {}))
        contexts.append(dict(
            start=start, end=end, assignments=assignments, attendance=attendance,
            corrected_minutes=corrected_minutes,
            first=assignment_for(assignments, start), last=assignment_for(assignments, end),
        ))
        schedule_ids.update(row.work_schedule_id for row in assignments)
    days = await _load_schedule_days(db, company_id=company_id, schedule_ids=schedule_ids)

    def scheduled_minutes(assignment, day):
        schedule_day = days.get((assignment.work_schedule_id, day.isoweekday()))
        try:
            return _scheduled_minutes_for_day(schedule_day) if schedule_day else 0
        except PayrollInputDerivationError as exc:
            raise Error(str(exc)) from exc

    current = period.start_date
    index = 0
    working_days = 0
    eligible = True
    while current <= period.end_date:
        while index < len(contexts) and current > contexts[index]['end']:
            index += 1
        context = contexts[index] if index < len(contexts) else None
        employed = context is not None and current >= context['start']
        if employed:
            minutes = scheduled_minutes(assignment_for(context['assignments'], current), current)
        elif index == 0:
            minutes = scheduled_minutes(contexts[0]['first'], current)
        elif index == len(contexts):
            minutes = scheduled_minutes(contexts[-1]['last'], current)
        else:
            previous_minutes = scheduled_minutes(contexts[index - 1]['last'], current)
            next_minutes = scheduled_minutes(contexts[index]['first'], current)
            if (previous_minutes > 0) != (next_minutes > 0):
                raise Error('Conflicting USC working-day schedules between primary contracts')
            minutes = previous_minutes
        if minutes > 0:
            working_days += 1
            if not employed:
                eligible = False
            else:
                record = context['attendance'].get(current)
                worked = context['corrected_minutes'].get(
                    current.isoformat(), record.worked_minutes if record else 0,
                )
                if worked < minutes:
                    eligible = False
        current += timedelta(days=1)
    return eligible and working_days > 0
