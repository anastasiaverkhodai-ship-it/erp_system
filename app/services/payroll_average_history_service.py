"""Derive average-pay inputs from complete, attributed imported months.

The ordinary full-month reference window is derived from employment. This
service validates optional supplied dates and derives documented salary substitution
for paid vacation. Unsupported earning classifications remain explicit errors.
"""
from calendar import monthrange
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
from sqlalchemy import select
from app.models.employment_contract import EmploymentContract
from app.models.leave_request import LeaveRequest, LeaveRequestStatus, LeaveType, PAID_VACATION_TYPES
from app.models.payroll import PayrollCalculation, PayrollCalculationLine, PayrollPeriod
from app.models.payroll_opening import PayrollEarningsHistory
from app.services.payroll_mutation_guard import serialized_payroll_mutation
from app.services.payroll_vacation_service import (
    calculate_vacation_pay, get_vacation_calculation_for_leave,
    PayrollVacationConflictError,
)


class PayrollAverageHistoryError(ValueError):
    pass


class PayrollAverageHistoryNotFoundError(PayrollAverageHistoryError):
    pass


RULE_CODE = 'UA_VACATION_VERIFIED_HISTORY'
RULE_VERSION = '5-bonus-allocation-4928-IX'
SUPPORTED_SAVED_VERSIONS = {'1-calendar-4928-IX', '2-calendar-4928-IX', '3-hire-calendar-4928-IX', '4-salary-substitution-4928-IX', RULE_VERSION}
# Full days covered by Law 2136-IX and the verified extension 4928-IX.
# Do not assume later extensions. Historical eligible days come from imports.
CALENDAR_RULE_START = date(2022, 3, 24)
CALENDAR_RULE_END = date(2026, 10, 30)


def next_month(day):
    return (day.replace(day=28) + timedelta(days=4)).replace(day=1)


async def derive_leave_average_history(db, *, company_id, leave_request_id,
                                      reference_period_start=None, reference_period_end=None, salary_substitution=None, _leave_override=None, _allow_empty_sick=False, _insurance_exclusions=()):
    leave = await db.scalar(select(LeaveRequest).where(
        LeaveRequest.company_id == company_id, LeaveRequest.id == leave_request_id))
    if leave is None:
        raise PayrollAverageHistoryNotFoundError('Leave request not found')
    if _leave_override is not None:
        if _leave_override.id!=leave.id or _leave_override.company_id!=company_id:
            raise PayrollAverageHistoryError('Average-history calendar ownership mismatch')
        leave=_leave_override
    if leave.status != LeaveRequestStatus.APPROVED:
        raise PayrollAverageHistoryError('Average pay requires approved leave')
    if leave.leave_type not in PAID_VACATION_TYPES | {LeaveType.SICK}:
        raise PayrollAverageHistoryError('Average pay supports annual or sick leave')
    contract = await db.scalar(select(EmploymentContract).where(
        EmploymentContract.company_id == company_id,
        EmploymentContract.id == leave.employment_contract_id))
    if contract is None or contract.status == 'cancelled':
        raise PayrollAverageHistoryError('Active employment is required')
    if leave.start_date < contract.start_date or (contract.end_date and leave.end_date > contract.end_date):
        raise PayrollAverageHistoryError('Leave falls outside employment')
    if (reference_period_start is None) != (reference_period_end is None):
        raise PayrollAverageHistoryError('Supply both reference dates or neither')
    last = leave.start_date.replace(day=1) - timedelta(days=1)
    earliest = date(leave.start_date.year - 1, leave.start_date.month, 1)
    employment_start = contract.start_date
    if leave.leave_type in PAID_VACATION_TYPES and contract.start_date > earliest:
        from app.services.payroll_reference_period_service import vacation_employment_month_start
        employment_start = await vacation_employment_month_start(db,
            company_id=company_id, contract=contract)
    if leave.leave_type == LeaveType.SICK and employment_start.day != 1:
        # Procedure 1266 uses completed calendar months; the first-working-day
        # exception of vacation Procedure 100 does not apply to sick pay.
        employment_start = next_month(employment_start)
    if leave.leave_type in PAID_VACATION_TYPES and max(earliest, employment_start) > last:
        if reference_period_start is not None and (reference_period_start, reference_period_end) != (earliest, last):
            raise PayrollAverageHistoryError('Salary substitution uses the preceding twelve calendar months')
        return await _vacation_salary_basis(db, company_id=company_id, contract=contract, leave=leave,
            earliest=earliest, last=last, context=salary_substitution, evidence=[])
    start = reference_period_start or max(earliest, employment_start)
    end = reference_period_end or last
    if start.day != 1 or end != last or start < earliest or start > end:
        raise PayrollAverageHistoryError('Select complete months within the twelve months preceding leave')
    if start != max(earliest, employment_start):
        raise PayrollAverageHistoryError('Reference window must include all applicable completed months')
    from app.services.payroll_revision_service import current_calculation_filter
    calculations = (await db.execute(select(PayrollCalculation, PayrollPeriod).join(PayrollPeriod,
        (PayrollPeriod.id == PayrollCalculation.payroll_period_id) &
        (PayrollPeriod.company_id == PayrollCalculation.company_id)).where(
            PayrollCalculation.company_id == company_id,
            PayrollCalculation.employment_contract_id == contract.id,
            PayrollPeriod.start_date <= end, PayrollPeriod.end_date >= start,
            current_calculation_filter()))).all()
    histories = list((await db.scalars(select(PayrollEarningsHistory).where(
        PayrollEarningsHistory.company_id == company_id,
        PayrollEarningsHistory.employment_contract_id == contract.id,
        PayrollEarningsHistory.month >= start, PayrollEarningsHistory.month <= end,
    ).order_by(PayrollEarningsHistory.month))).all())
    months = []
    cursor = start
    while cursor <= end:
        months.append(cursor)
        cursor = next_month(cursor)
    if len({row.cutover_date for row in histories}) > 1:
        raise PayrollAverageHistoryError('Historical months have inconsistent cutover dates')
    purpose = 'vacation' if leave.leave_type in PAID_VACATION_TYPES else 'sick'
    if _insurance_exclusions:
        if purpose!='sick':
            raise PayrollAverageHistoryError('Insurance absence classifications cannot change vacation history')
        from app.services.payroll_insurance_absence_validation import validate_documented_absences
        await validate_documented_absences(db,company_id=company_id,contract_id=contract.id,
            start=start,end=end,exclusions=_insurance_exclusions)
    imported = {row.month: row for row in histories}
    sources = []
    for month in months:
        month_end = month.replace(day=monthrange(month.year, month.month)[1])
        matches = [(c, p) for c, p in calculations if p.start_date <= month_end and p.end_date >= month]
        row = imported.get(month)
        if row is not None and matches:
            raise PayrollAverageHistoryError('Historical month duplicates ERP earnings: ' + month.isoformat())
        if row is None:
            if not matches:
                raise PayrollAverageHistoryError('Incomplete earnings history: ' + month.isoformat())
            if len(matches) != 1:
                raise PayrollAverageHistoryError('ERP earnings require an unambiguous supported classification')
            calculation, period = matches[0]
            if histories and month < histories[0].cutover_date:
                raise PayrollAverageHistoryError('ERP earnings precede the historical cutover date')
            sources.append(await _erp_vacation_source(db, company_id=company_id,
                contract_id=contract.id, calculation=calculation, period=period,
                month=month, month_end=month_end, purpose=purpose, _insurance_exclusions=_insurance_exclusions))
            continue
        if _insurance_exclusions and not _allow_empty_sick and any(item.start<=month_end and item.end>=month for item in _insurance_exclusions):
            raise PayrollAverageHistoryError('ERP absence classifications cannot override imported history')
        earnings = Decimal(getattr(row, purpose + '_earnings'))
        days = Decimal(getattr(row, purpose + '_days'))
        if month_end >= row.cutover_date or not row.source_reference or not row.source_reference.strip():
            raise PayrollAverageHistoryError('Historical source requires a completed month and supporting reference')
        if not earnings.is_finite() or earnings < 0 or not days.is_finite() or not 0 <= days <= month_end.day:
            raise PayrollAverageHistoryError('Invalid historical earnings or eligible days')
        if earnings > 0 and days == 0:
            raise PayrollAverageHistoryError('Historical earnings require eligible days')
        sources.append(dict(source_type='earnings_history', source_id=row.id,
            source_period_start=row.month, source_period_end=month_end,
            earnings_amount=earnings, eligible_days=days, source_reference=row.source_reference))
    if purpose == 'vacation':
        from app.services.payroll_bonus_average_service import bonus_average_sources
        sources.extend(await bonus_average_sources(db,company_id=company_id,contract_id=contract.id,
            start=start,end=end,sources=sources))
    earnings = sum((s['earnings_amount'] for s in sources), Decimal(0))
    days = sum((s['eligible_days'] for s in sources), Decimal(0))
    if days <= 0 or earnings <= 0:
        if purpose == 'vacation':
            return await _vacation_salary_basis(db, company_id=company_id, contract=contract, leave=leave,
                earliest=earliest, last=last, context=salary_substitution, evidence=sources)
        if not (_allow_empty_sick and purpose == 'sick' and days == 0 and earnings == 0):
            raise PayrollAverageHistoryError('No positive historical basis; a statutory replacement-salary calculation is required')
    if salary_substitution is not None:
        raise PayrollAverageHistoryError('Salary substitution cannot replace positive actual earnings')
    return dict(company_id=company_id, leave_request_id=leave.id,
        employment_contract_id=contract.id, purpose=purpose,
        reference_period_start=start, reference_period_end=end,
        eligible_earnings=earnings, eligible_days=days, currency_code='UAH',
        average_daily_amount=(earnings / days).quantize(Decimal('.000001'), rounding=ROUND_HALF_UP) if days else Decimal(0),
        sources=sources)


@serialized_payroll_mutation(PayrollAverageHistoryError)
async def calculate_vacation_from_history(db, *, company_id, leave_request_id,
                                         reference_period_start=None, reference_period_end=None, calculated_by, salary_substitution=None):
    if (reference_period_start is None) != (reference_period_end is None):
        raise PayrollAverageHistoryError('Supply both reference dates or neither')
    existing = await get_vacation_calculation_for_leave(db, company_id=company_id,
        leave_request_id=leave_request_id)
    if existing is not None:
        from app.services.payroll_vacation_service import list_vacation_calculation_sources
        saved = await list_vacation_calculation_sources(db, company_id=company_id, vacation_calculation_id=existing.id)
        replacements = [s for s in saved if s.source_type == 'salary_substitution']
        request = salary_substitution.model_dump(mode='json') if salary_substitution else None
        saved_request = replacements[0].basis_snapshot.get('request') if replacements and replacements[0].basis_snapshot else None
        if request != saved_request:
            raise PayrollVacationConflictError('Existing vacation calculation has different salary substitution evidence')
        if (existing.rule_code != RULE_CODE or existing.rule_version not in SUPPORTED_SAVED_VERSIONS
            or existing.reference_period_start != (reference_period_start or existing.reference_period_start)
            or existing.reference_period_end != (reference_period_end or existing.reference_period_end)):
            raise PayrollVacationConflictError('Existing vacation calculation has different request data; use a correction')
        return existing
    basis = await derive_leave_average_history(db, company_id=company_id,
        leave_request_id=leave_request_id, reference_period_start=reference_period_start,
        reference_period_end=reference_period_end, salary_substitution=salary_substitution)
    leave = await db.scalar(select(LeaveRequest).where(
        LeaveRequest.company_id == company_id, LeaveRequest.id == leave_request_id))
    if not CALENDAR_RULE_START <= leave.start_date <= leave.end_date <= CALENDAR_RULE_END:
        raise PayrollAverageHistoryError('Leave calendar requires a verified rule for these dates')
    if basis['purpose'] != 'vacation':
        raise PayrollAverageHistoryError('Vacation calculation requires annual leave')
    return await calculate_vacation_pay(db, company_id=company_id, leave_request_id=leave_request_id,
        reference_period_start=basis['reference_period_start'], reference_period_end=basis['reference_period_end'],
        eligible_earnings=basis['eligible_earnings'], eligible_days=basis['eligible_days'],
        rule_code=RULE_CODE, rule_version=RULE_VERSION, calculated_by=calculated_by,
        sources=basis['sources'])


async def _erp_vacation_source(db, *, company_id, contract_id, calculation, period, month, month_end, purpose="vacation", _insurance_exclusions=()):
    """Classify dated earnings and verify paid leave against its saved source."""
    if period.status != 'finalized' or period.start_date != month or period.end_date != month_end:
        raise PayrollAverageHistoryError('ERP source requires a finalized complete payroll month')
    if not CALENDAR_RULE_START <= month <= month_end <= CALENDAR_RULE_END:
        raise PayrollAverageHistoryError('ERP reference calendar requires a verified dated rule')
    if calculation.currency_code != 'UAH':
        raise PayrollAverageHistoryError('ERP source must be denominated in UAH')
    lines = list((await db.scalars(select(PayrollCalculationLine).where(
        PayrollCalculationLine.company_id == company_id,
        PayrollCalculationLine.payroll_calculation_id == calculation.id))).all())
    if not lines or any(line.line_type not in {'salary', 'supplement', 'vacation_pay', 'sick_pay', 'minimum_wage', 'leave_compensation'} for line in lines):
        raise PayrollAverageHistoryError('ERP non-salary earnings require an explicit average-pay classification')
    earnings = sum((Decimal(line.amount) for line in lines), Decimal(0))
    if earnings != calculation.gross_amount or any(line.currency_code != 'UAH' for line in lines):
        raise PayrollAverageHistoryError('ERP source lines do not reconcile to gross earnings')
    leaves = list((await db.scalars(select(LeaveRequest).where(
        LeaveRequest.company_id == company_id, LeaveRequest.employment_contract_id == contract_id,
        LeaveRequest.status == LeaveRequestStatus.APPROVED))).all())
    from app.models.payroll_sick_leave import PayrollSickLeaveCalculation
    from app.services.payroll_sick_allocation import effective_sick_leave
    frozen_calendars=(calculation.minimum_wage_assessment or {}).get('correction_basis',{}).get('payload',{}).get('sick_calendar_sources',{})
    sick_ids={line.source_sick_leave_calculation_id for line in lines if line.line_type=='sick_pay'}
    sources=list((await db.scalars(select(PayrollSickLeaveCalculation).where(
        PayrollSickLeaveCalculation.company_id==company_id,
        PayrollSickLeaveCalculation.id.in_(sick_ids|set(frozen_calendars.values()))))).all())
    by_leave={source.leave_request_id:source for source in sources}
    projected=[]
    for leave in leaves:
        source=by_leave.get(leave.id)
        if source is not None:
            leave=effective_sick_leave(source,leave)
            leave.frozen_sick_source_id=source.id
        if leave.start_date<=month_end and leave.end_date>=month:projected.append(leave)
    leaves=projected
    classified_ids={item.leave_request_id for item in _insurance_exclusions if item.leave_request_id is not None}
    if any(leave.id not in classified_ids and leave.leave_type not in PAID_VACATION_TYPES | {LeaveType.UNPAID, LeaveType.SICK} for leave in leaves):
        raise PayrollAverageHistoryError('ERP other absences require an explicit average-pay classification')
    await _verify_paid_leave_lines(db, company_id=company_id, contract_id=contract_id,
        leaves=leaves, lines=lines, month=month, month_end=month_end, calculation_id=calculation.id,
        _unpaid_classified_ids={leave.id for leave in leaves if leave.id in classified_ids and leave.leave_type in {LeaveType.SOCIAL,LeaveType.OTHER}})
    excluded_earnings = await _excluded_supplement_earnings(db, company_id=company_id,
        calculation=calculation, lines=lines, month=month, month_end=month_end, purpose=purpose)
    from app.models.payroll_leave_compensation import PayrollLeaveCompensationLine, PayrollLeaveCompensation
    for line in lines:
        if line.line_type != 'leave_compensation':
            continue
        from app.models.payroll_leave_correction import PayrollLeaveCompensationExtraSource
        extra_id=getattr(line,'source_leave_compensation_extra_id',None)
        model=PayrollLeaveCompensationExtraSource if extra_id is not None else PayrollLeaveCompensationLine
        source_id=extra_id if extra_id is not None else line.source_leave_compensation_line_id
        saved=(await db.execute(select(model,PayrollLeaveCompensation).join(PayrollLeaveCompensation,
            (PayrollLeaveCompensation.company_id==model.company_id)&(PayrollLeaveCompensation.id==model.compensation_id))
            .where(model.company_id==company_id,model.id==source_id,
                PayrollLeaveCompensation.payroll_input_id==calculation.payroll_input_id,
                PayrollLeaveCompensation.employment_contract_id==contract_id))).one_or_none()
        if saved is None:raise PayrollAverageHistoryError('Compensation earning has no immutable source')
        from app.services.payroll_leave_correction_sources import calculation_leave_snapshot
        corrected=await calculation_leave_snapshot(db,company_id=company_id,calculation_id=calculation.id,
            target_kind='compensation',target_id=saved[1].id)
        if corrected:
            kind='extra' if extra_id is not None else 'original'
            item=next((item for item in corrected['lines'] if item['source_id']==source_id and item.get('source_kind','original')==kind),None)
            if item is None:raise PayrollAverageHistoryError('Compensation correction source is incomplete')
            expected_amount,expected_days=Decimal(item['amount']),Decimal(item['quantity'])
        elif extra_id is not None:
            raise PayrollAverageHistoryError('Additional compensation requires reviewed correction evidence')
        else:
            expected_amount,expected_days=saved[0].amount,saved[0].compensated_days
        if expected_amount!=line.amount or expected_days!=line.quantity:
            raise PayrollAverageHistoryError('Compensation earning differs from its immutable source')
        if purpose == 'vacation':
            excluded_earnings += Decimal(line.amount)

    if purpose == 'sick':
        from app.models.payroll_statutory import PayrollStatutoryResult, PayrollStatutoryResultLine
        tax = (await db.execute(select(PayrollStatutoryResult, PayrollStatutoryResultLine)
            .join(PayrollStatutoryResultLine,
                (PayrollStatutoryResultLine.company_id == PayrollStatutoryResult.company_id) &
                (PayrollStatutoryResultLine.payroll_statutory_result_id == PayrollStatutoryResult.id))
            .where(PayrollStatutoryResult.company_id == company_id,
                PayrollStatutoryResult.payroll_calculation_id == calculation.id,
                PayrollStatutoryResultLine.component == 'unified_social_contribution'))).all()
        if len(tax) > 1:
            from app.models.payroll_statutory import PayrollDatedStatutorySeal, PayrollStatutoryLineSource
            seal = await db.get(PayrollDatedStatutorySeal, (company_id, tax[0][0].id))
            linked = list((await db.scalars(select(PayrollStatutoryLineSource).where(
                PayrollStatutoryLineSource.company_id == company_id,
                PayrollStatutoryLineSource.statutory_line_id.in_([item.id for _, item in tax])))).all())
            amounts = {}
            for item in linked:
                amounts[item.payroll_calculation_line_id] = amounts.get(item.payroll_calculation_line_id, Decimal(0)) + item.source_amount
            expected = {line.id: line.amount for line in lines}
            if (seal is None or amounts != expected or
                    sum((item.amount for _, item in tax), Decimal(0)) != tax[0][0].employer_contribution_amount):
                raise PayrollAverageHistoryError('Multiple dated USC lines require attributed sick-pay income allocation')
        if not tax or any(header.gross_amount != calculation.gross_amount for header, _ in tax):
            raise PayrollAverageHistoryError('Sick-pay ERP history requires reconciled assessed USC')
        # The monthly assessment may contain several authenticated rate windows.
        # A reduced rate does not exclude that window's earnings from history.
        if sum((line.base_amount for _, line in tax), Decimal(0)) < calculation.gross_amount:
            raise PayrollAverageHistoryError('Capped USC earnings require attributed sick-pay income allocation')
        excluded_earnings += sum((Decimal(line.amount) for line in lines if line.line_type == 'sick_pay'), Decimal(0))
    earnings -= excluded_earnings
    from app.models.time_attendance import AttendanceRecord as Attendance
    attendance = list((await db.scalars(select(Attendance).where(Attendance.company_id == company_id,
        Attendance.employment_contract_id == contract_id, Attendance.work_date >= month,
        Attendance.work_date <= month_end))).all())
    corrected = ((calculation.minimum_wage_assessment or {}).get('correction_basis', {})
                 .get('payload', {}).get('attendance_day_minutes', {}))
    # Approved absences have already been reconciled with their pay sources.
    # A corrected zero-work day inside that calendar is classified, not an
    # unexplained absence. Days outside it must still fail closed.
    def classified_absence(day):
        return any(leave.start_date <= day <= leave.end_date for leave in leaves)

    if any(not classified_absence(row.work_date) and
            (corrected[row.work_date.isoformat()] == 0 if row.work_date.isoformat() in corrected
             else row.status == 'absent') for row in attendance):
        raise PayrollAverageHistoryError('Unclassified absence in ERP reference month')
    excluded = set()
    for leave in leaves:
        if leave.id not in classified_ids and leave.leave_type not in ({LeaveType.UNPAID, LeaveType.SICK} if purpose == 'sick' else {LeaveType.UNPAID}):
            continue
        day = max(month, leave.start_date)
        while day <= min(month_end, leave.end_date):
            excluded.add(day)
            day += timedelta(days=1)
    days = Decimal(month_end.day - len(excluded))
    if days == 0 and earnings:
        raise PayrollAverageHistoryError('ERP earnings have no eligible calendar days')
    return dict(source_type='payroll_calculation', source_id=calculation.id,
        source_period_start=month, source_period_end=month_end,
        earnings_amount=earnings, eligible_days=days,
        source_reference=(f'ERP payroll calculation {calculation.id}, revision {calculation.revision}; '
                          f'average rule {RULE_VERSION}; excluded one-off earnings {excluded_earnings:.2f}'
                          if purpose == 'vacation' else
                          f'ERP sick-pay basis {calculation.id}; assessed USC; excluded earnings {excluded_earnings:.2f}'))


async def _excluded_supplement_earnings(db, *, company_id, calculation, lines, month, month_end, purpose="vacation"):
    from app.models.payroll_supplement import PayrollSupplement
    excluded = Decimal(0)
    seen = set()
    for line in lines:
        if line.line_type != 'supplement':
            continue
        source = await db.scalar(select(PayrollSupplement).where(
            PayrollSupplement.company_id == company_id, PayrollSupplement.id == line.source_supplement_id,
            PayrollSupplement.payroll_input_id == calculation.payroll_input_id))
        if source is None or source.cancelled_at is not None or source.id in seen:
            raise PayrollAverageHistoryError('Missing, cancelled or duplicated supplement source')
        seen.add(source.id)
        if not month <= source.work_date <= month_end or not source.source_reference.strip():
            raise PayrollAverageHistoryError('Supplement needs an attributed earning month')
        if purpose == 'sick':
            if source.kind == 'hardship':
                raise PayrollAverageHistoryError('Hardship assistance requires a verified USC income classification')
            if source.kind not in {'bonus', 'holiday_bonus', 'night', 'overtime', 'rest_day', 'regular_extra'}:
                raise PayrollAverageHistoryError('Unclassified sick-pay earning')
            if source.kind in {'bonus', 'holiday_bonus'} and Decimal(line.amount) != Decimal(source.amount):
                raise PayrollAverageHistoryError('Bonus differs from its attributed source amount')
            continue
        if source.kind in {'holiday_bonus', 'hardship'}:
            if Decimal(line.amount) != Decimal(source.amount):
                raise PayrollAverageHistoryError('One-off supplement differs from its source amount')
            excluded += Decimal(line.amount)
        elif source.kind == 'bonus':
            if source.average_basis is None:
                raise PayrollAverageHistoryError('Performance bonus requires allocation over its earning period')
            if Decimal(line.amount) != Decimal(source.amount):
                raise PayrollAverageHistoryError('Bonus differs from its attributed source amount')
            excluded += Decimal(line.amount)
        elif source.kind not in {'night', 'overtime', 'rest_day', 'regular_extra'}:
            raise PayrollAverageHistoryError('Performance bonus requires allocation over its earning period')
    return excluded


async def _verify_paid_leave_lines(db, *, company_id, contract_id, leaves, lines, month, month_end, calculation_id=None, _unpaid_classified_ids=frozenset()):
    from app.models.payroll_vacation import PayrollVacationCalculation
    from app.models.payroll_sick_leave import PayrollSickLeaveCalculation
    from app.services.payroll_leave_allocation import allocate_leave_amount
    expected = {}
    occupied = set()
    for leave in leaves:
        lower,upper=max(month,leave.start_date),min(month_end,leave.end_date)
        covered={lower+timedelta(days=i) for i in range((upper-lower).days+1)}
        if leave.leave_type == LeaveType.UNPAID or leave.id in _unpaid_classified_ids:
            if covered&occupied:raise PayrollAverageHistoryError('Overlapping approved absences in reference month')
            occupied.update(covered)
            continue
        vacation = leave.leave_type in PAID_VACATION_TYPES
        model = PayrollVacationCalculation if vacation else PayrollSickLeaveCalculation
        source = await db.scalar(select(model).where(model.company_id == company_id,
            model.employment_contract_id == contract_id, model.leave_request_id == leave.id,
            model.id==leave.frozen_sick_source_id if hasattr(leave,'frozen_sick_source_id') else True))
        if source is None:
            raise PayrollAverageHistoryError('Approved paid absence has no calculated pay source')
        days = source.leave_days if vacation else source.sick_days
        if days != (leave.end_date - leave.start_date).days + 1 or source.currency_code != 'UAH':
            raise PayrollAverageHistoryError('Paid absence dates or currency differ from its saved calculation')
        amount = source.vacation_pay_amount if vacation else source.sick_pay_amount
        if vacation:
            quantity, allocated = allocate_leave_amount(start=leave.start_date, end=leave.end_date,
                period_start=month, period_end=month_end, amount=amount)
        else:
            from app.services.payroll_sick_allocation import sick_period_amount
            try:
                quantity, allocated = sick_period_amount(source, leave, month, month_end)
            except ValueError as exc:
                raise PayrollAverageHistoryError(str(exc)) from exc
        if vacation and calculation_id is not None:
            from app.services.payroll_leave_correction_sources import calculation_leave_snapshot,vacation_values
            corrected=await calculation_leave_snapshot(db,company_id=company_id,calculation_id=calculation_id,
                target_kind='vacation',target_id=source.id)
            if corrected:
                values=vacation_values(corrected,month,month_end)
                quantity,allocated=values['quantity'],values['amount']
                covered={date.fromisoformat(value) for value in corrected['used_dates'] if month.isoformat()<=value<=month_end.isoformat()}
                if not quantity:
                    continue
        if covered&occupied:raise PayrollAverageHistoryError('Overlapping approved absences in reference month')
        occupied.update(covered)
        expected[('vacation_pay' if vacation else 'sick_pay', source.id)] = (Decimal(quantity), allocated)
    actual = {}
    for line in lines:
        if line.line_type not in {'vacation_pay', 'sick_pay'}:
            continue
        source_id = line.source_vacation_calculation_id if line.line_type == 'vacation_pay' else line.source_sick_leave_calculation_id
        key = (line.line_type, source_id)
        if key in actual:
            raise PayrollAverageHistoryError('Duplicate paid absence in reference calculation')
        actual[key] = (Decimal(line.quantity), Decimal(line.amount))
    if expected != actual:
        raise PayrollAverageHistoryError('Paid absence lines do not reconcile to their monthly source allocation')


async def _vacation_salary_basis(db, *, company_id, contract, leave, earliest, last, context, evidence):
    import json
    from app.services.payroll_leave_compensation_basis_service import _salary_substitution_basis
    basis = await _salary_substitution_basis(db, company_id=company_id, contract=contract,
        compensation_date=leave.start_date, start=earliest, end=last, context=context, evidence=evidence)
    source = basis['sources'][0]
    earnings = basis['eligible_earnings'].quantize(Decimal('.01'), rounding=ROUND_HALF_UP)
    days = basis['eligible_days']
    snapshot = json.loads(json.dumps(dict(source, request=context.model_dump(mode='json')), default=str))
    return dict(company_id=company_id, leave_request_id=leave.id, employment_contract_id=contract.id,
        purpose='vacation', reference_period_start=earliest, reference_period_end=last,
        eligible_earnings=earnings, eligible_days=days, currency_code='UAH',
        average_daily_amount=(earnings/days).quantize(Decimal('.000001'), rounding=ROUND_HALF_UP),
        sources=[dict(source_type='salary_substitution', source_id=source['source_id'],
            source_period_start=earliest, source_period_end=last, earnings_amount=earnings,
            eligible_days=days, source_reference='Order 100 salary substitution; documented basis attached',
            basis_snapshot=snapshot)])
