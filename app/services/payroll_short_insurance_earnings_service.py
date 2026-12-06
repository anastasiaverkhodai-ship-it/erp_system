"""Actual documented short-period wages under Procedure 1266 p3/p27."""
from datetime import timedelta
from decimal import Decimal as D
from sqlalchemy import select
from app.models.employment_contract import EmploymentContract
from app.models.leave_request import LeaveRequest
from app.models.payroll_short_insurance_earnings import PayrollShortInsuranceEarnings
from app.schemas.payroll_short_insurance_earnings import ShortInsuranceEarnings
from app.services.payroll_insurance_evidence_service import PayrollInsuranceEvidenceError


def next_month(day):
    return (day.replace(day=28)+timedelta(days=4)).replace(day=1)


async def validate_short_packet(db, *, company_id, employee_id, case_start, packet):
    packet=ShortInsuranceEarnings.model_validate(packet)
    contract=await db.scalar(select(EmploymentContract).where(EmploymentContract.company_id==company_id,
        EmploymentContract.id==packet.employment_contract_id))
    if contract is None or contract.employee_id!=employee_id or contract.status=='cancelled':
        raise PayrollInsuranceEvidenceError('Actual earnings belong to another employment contract')
    if contract.end_date is not None and case_start>contract.end_date:
        raise PayrollInsuranceEvidenceError('Insurance case starts after documented employment ended')
    first_full=contract.start_date if contract.start_date.day==1 else next_month(contract.start_date)
    if first_full<case_start.replace(day=1):
        raise PayrollInsuranceEvidenceError('Completed reference months must use the ordinary history calculation')
    if packet.periods[0].start!=contract.start_date or packet.periods[-1].end!=case_start-timedelta(days=1):
        raise PayrollInsuranceEvidenceError('Actual earnings must cover employment start through the day before the case')
    excluded=packet.excluded_dates()
    leaves=list((await db.scalars(select(LeaveRequest).where(LeaveRequest.company_id==company_id,
        LeaveRequest.employment_contract_id==contract.id,LeaveRequest.status=='approved',
        LeaveRequest.start_date<case_start,LeaveRequest.end_date>=contract.start_date))).all())
    for leave in leaves:
        if leave.leave_type in {'social','other'}:
            raise PayrollInsuranceEvidenceError('Short reference period has an unclassified approved absence')
        if leave.leave_type not in {'sick','unpaid'}:
            continue
        reason='temporary_incapacity' if leave.leave_type=='sick' else 'unpaid_leave'
        matching=set()
        for item in packet.exclusions:
            if item.reason==reason:
                day=item.start
                while day<=item.end:
                    matching.add(day);day+=timedelta(days=1)
        day=max(leave.start_date,contract.start_date)
        while day<=min(leave.end_date,case_start-timedelta(days=1)):
            if day not in matching:
                raise PayrollInsuranceEvidenceError('Approved absence is missing from documented short-period exclusions')
            day+=timedelta(days=1)
    normalized=[]
    for period in packet.periods:
        days=(period.end-period.start).days+1-sum(period.start<=day<=period.end for day in excluded)
        if not days and period.contribution_bearing_earnings:
            raise PayrollInsuranceEvidenceError('Actual earnings have no eligible calendar days')
        normalized.append(dict(period_start=period.start,period_end=period.end,
            earnings=period.contribution_bearing_earnings,eligible_days=days,document=period.document.model_dump(mode='json')))
    return packet,normalized


async def persist_short_rows(db, *, evidence):
    _,rows=await validate_short_packet(db,company_id=evidence.company_id,employee_id=evidence.employee_id,
        case_start=evidence.case_start,packet=evidence.short_earnings)
    db.add_all([PayrollShortInsuranceEarnings(company_id=evidence.company_id,insurance_evidence_id=evidence.id,**values) for values in rows])
    await db.flush()


async def verified_short_rows(db, *, evidence):
    packet,expected=await validate_short_packet(db,company_id=evidence.company_id,employee_id=evidence.employee_id,
        case_start=evidence.case_start,packet=evidence.short_earnings)
    rows=list((await db.scalars(select(PayrollShortInsuranceEarnings).where(
        PayrollShortInsuranceEarnings.company_id==evidence.company_id,
        PayrollShortInsuranceEarnings.insurance_evidence_id==evidence.id).order_by(PayrollShortInsuranceEarnings.period_start))).all())
    if len(rows)!=len(expected) or any(any(getattr(row,key)!=value for key,value in values.items()) for row,values in zip(rows,expected)):
        raise PayrollInsuranceEvidenceError('Actual earnings rows differ from the reviewed documents')
    return packet,rows


async def short_earnings_basis(db, *, evidence, contract):
    packet,rows=await verified_short_rows(db,evidence=evidence)
    if packet.employment_contract_id!=contract.id:
        raise PayrollInsuranceEvidenceError('Actual earnings belong to another calculation contract')
    earnings=sum((row.earnings for row in rows),D(0));days=sum(row.eligible_days for row in rows)
    if days==0 and earnings==0:
        from app.services.payroll_sick_first_day_service import first_day_salary_basis
        return await first_day_salary_basis(db,company_id=evidence.company_id,contract=contract,
            case_start=evidence.case_start,limited=evidence.recent_service_months<6,
            _documented_empty_reference=(rows[0].period_start,rows[-1].period_end),
            _minimum_wage_evidence=evidence if evidence.minimum_salary is not None else None)
    if days<=0 or earnings<=0:
        raise PayrollInsuranceEvidenceError('Zero earnings without fully documented excluded days cannot substitute salary')
    return dict(reference_period_start=rows[0].period_start,reference_period_end=rows[-1].period_end,
        eligible_earnings=earnings,eligible_days=D(days),basis_method='reviewed_actual_short_period',
        sources=[dict(source_type='short_insurance_earnings',source_id=row.id,source_period_start=row.period_start,
            source_period_end=row.period_end,earnings_amount=row.earnings,eligible_days=D(row.eligible_days),
            source_reference=row.document['reference'][:255]) for row in rows])
